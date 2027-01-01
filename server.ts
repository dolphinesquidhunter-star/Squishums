import { spawn } from 'node:child_process';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { Readable } from 'node:stream';
import { pipeline } from 'node:stream/promises';
import { fileURLToPath } from 'node:url';
import express, { type Express, type Request, type Response } from 'express';
import {
  MAX_DRIVE_DOWNLOAD_BYTES,
  PROFILE_ID_RE,
  SUPPORTED_OPERATING_MODES,
  buildDriveFileUrl,
  buildDriveSearchQuery,
  buildLocalBrainUrl,
  classifyDriveFileKind,
  extractBearerToken,
  normalizeOperationalState,
  resolveBridgeSettings,
  resolveSafeTargetDbPath,
  validateControlPayload,
  validateDriveImportPayload,
  verifySameOriginHeader,
} from './serverOps';

const __filename = fileURLToPath(import.meta.url);
const __dirname = path.dirname(__filename);

const DEFAULT_ROOT_DIR = __dirname;
const PORT = Number(process.env.PORT || 3000);
const HOST = '0.0.0.0';

interface CommandResult {
  code: number | null;
  stdout: string;
  stderr: string;
  timedOut: boolean;
}

function runPython(
  rootDir: string,
  args: string[],
  options: { stdinText?: string; timeoutMs?: number } = {}
): Promise<CommandResult> {
  const timeoutMs = options.timeoutMs ?? 25_000;
  return new Promise((resolve, reject) => {
    const child = spawn('python3', args, {
      cwd: rootDir,
      shell: false,
      stdio: ['pipe', 'pipe', 'pipe'],
      env: {
        ...process.env,
        PYTHONUNBUFFERED: '1',
      },
    });

    let stdout = '';
    let stderr = '';
    let timedOut = false;

    const timer = setTimeout(() => {
      timedOut = true;
      child.kill('SIGTERM');
    }, timeoutMs);

    child.stdout.setEncoding('utf8');
    child.stderr.setEncoding('utf8');
    child.stdout.on('data', (chunk: string) => {
      if (stdout.length < 512_000) {
        stdout += chunk;
      }
    });
    child.stderr.on('data', (chunk: string) => {
      if (stderr.length < 64_000) {
        stderr += chunk;
      }
    });

    child.on('error', (err: Error) => {
      clearTimeout(timer);
      reject(err);
    });

    child.on('close', (code: number | null) => {
      clearTimeout(timer);
      resolve({ code, stdout, stderr, timedOut });
    });

    if (options.stdinText !== undefined) {
      child.stdin.write(options.stdinText);
    }
    child.stdin.end();
  });
}

function loadAllowedProfiles(profilesPath: string): {
  activeCharacter: string | null;
  researchCharacter: string | null;
  allowedIds: Set<string>;
} {
  const allowedIds = new Set<string>();
  let activeCharacter: string | null = null;
  let researchCharacter: string | null = null;
  if (!fs.existsSync(profilesPath)) {
    return { activeCharacter, researchCharacter, allowedIds };
  }
  try {
    const raw = fs.readFileSync(profilesPath, 'utf8');
    const parsed = JSON.parse(raw) as {
      active_character?: unknown;
      research_character?: unknown;
      profiles?: Record<string, { name?: unknown }>;
    };
    if (typeof parsed.active_character === 'string' && parsed.active_character.trim()) {
      activeCharacter = parsed.active_character.trim();
    }
    if (typeof parsed.research_character === 'string' && parsed.research_character.trim()) {
      researchCharacter = parsed.research_character.trim();
    }
    const profiles = parsed.profiles && typeof parsed.profiles === 'object' ? parsed.profiles : {};
    for (const [pid, info] of Object.entries(profiles)) {
      const nameLow = typeof info?.name === 'string' ? info.name.trim().toLowerCase() : '';
      const pidLow = pid.trim().toLowerCase();
      if (pidLow && pidLow !== 'example_char' && nameLow !== 'examplechar' && PROFILE_ID_RE.test(pid)) {
        allowedIds.add(pid);
      }
    }
  } catch {
    // Profiles validation handled cleanly by Python layer
  }
  return { activeCharacter, researchCharacter, allowedIds };
}

function resolveValidatedProfileId(profilesPath: string, rawId: unknown): string | null {
  if (typeof rawId !== 'string') {
    return null;
  }
  const trimmed = rawId.trim();
  const { activeCharacter, researchCharacter, allowedIds } = loadAllowedProfiles(profilesPath);
  if (trimmed === 'active' && activeCharacter && allowedIds.has(activeCharacter)) {
    return activeCharacter;
  }
  if (trimmed === 'research' && researchCharacter && allowedIds.has(researchCharacter)) {
    return 'research';
  }
  if (PROFILE_ID_RE.test(trimmed) && allowedIds.has(trimmed)) {
    return trimmed;
  }
  return null;
}

function tryParseJsonObject(raw: string): Record<string, unknown> | null {
  const trimmed = raw.trim();
  if (!trimmed) {
    return null;
  }
  try {
    const parsed = JSON.parse(trimmed) as unknown;
    return parsed && typeof parsed === 'object' && !Array.isArray(parsed)
      ? (parsed as Record<string, unknown>)
      : null;
  } catch {
    return null;
  }
}

export interface WorkbenchAppOptions {
  rootDir?: string;
  portOverride?: number;
  dbPathOverride?: string;
}

export function createWorkbenchApp(options: WorkbenchAppOptions = {}): Express {
  const rootDir = path.resolve(options.rootDir ?? DEFAULT_ROOT_DIR);
  const profilesPath = path.join(rootDir, 'dod_profiles.json');
  const credentialsPath = path.join(rootDir, 'dod_local_credentials.json');
  const envFilePath = path.join(rootDir, '.env');
  const dbPathOverride = options.dbPathOverride;
  const portOverride = options.portOverride;

  const buildVerifyLauncherBaseArgs = (): string[] => {
    const args = ['-m', 'dod_bot_pkg.verify_launcher', '--dir', rootDir];
    if (portOverride !== undefined) {
      args.push('--port', String(portOverride));
    }
    if (dbPathOverride !== undefined) {
      args.push('--db', dbPathOverride);
    }
    return args;
  };

  const buildDevResearchBaseArgs = (): string[] => {
    const args = [
      '-m',
      'dod_bot_pkg.dev_research',
      '--profiles',
      profilesPath,
      '--credentials',
      credentialsPath,
      '--env-file',
      envFilePath,
    ];
    if (dbPathOverride !== undefined) {
      args.push('--db', dbPathOverride);
    }
    return args;
  };

  const app = express();
  app.set('trust proxy', 1);
  app.use(express.json({ limit: '16kb' }));

  app.get('/api/status', async (_req: Request, res: Response) => {
    res.setHeader('Cache-Control', 'no-store');
    try {
      const [valRes, runtimeRes] = await Promise.all([
        runPython(rootDir, [...buildDevResearchBaseArgs(), '--validate-credentials'], {
          timeoutMs: 20_000,
        }),
        runPython(rootDir, [...buildVerifyLauncherBaseArgs(), '--brain-status', '--json'], {
          timeoutMs: 15_000,
        }),
      ]);

      if (valRes.timedOut || valRes.code !== 0) {
        res.status(500).json({ error: 'Failed to inspect startup credential state.' });
        return;
      }

      const validationPayload = tryParseJsonObject(valRes.stdout);
      if (!validationPayload) {
        res.status(500).json({ error: 'Malformed credential status payload.' });
        return;
      }

      const runtimePayload =
        !runtimeRes.timedOut && runtimeRes.code === 0 ? tryParseJsonObject(runtimeRes.stdout) : null;
      const database =
        runtimePayload && typeof runtimePayload.database === 'object' && runtimePayload.database !== null
          ? runtimePayload.database
          : { exists: false, ok: false, status: 'unavailable' };
      const operationalState = normalizeOperationalState(runtimePayload?.overall_state);

      res.json({
        ...validationPayload,
        runtime: runtimePayload,
        operational_state: operationalState,
        database,
        supported_operating_modes: SUPPORTED_OPERATING_MODES,
        checkedAt: new Date().toISOString(),
      });
    } catch {
      res.status(500).json({ error: 'Internal status inspection error.' });
    }
  });

  app.post('/api/ops/diagnostics', verifySameOriginHeader, async (_req: Request, res: Response) => {
    res.setHeader('Cache-Control', 'no-store');
    try {
      const diagRes = await runPython(
        rootDir,
        [...buildVerifyLauncherBaseArgs(), '--diagnostics', '--json'],
        { timeoutMs: 25_000 }
      );
      if (diagRes.timedOut) {
        res.status(504).json({ error: 'Operational diagnostics timed out.' });
        return;
      }
      const parsed = tryParseJsonObject(diagRes.stdout);
      if (!parsed) {
        res.status(500).json({ error: 'Diagnostics runner produced unreadable output.' });
        return;
      }
      res.json(parsed);
    } catch {
      res.status(500).json({ error: 'Failed to execute operational diagnostics.' });
    }
  });

  app.post('/api/ops/brain/start', verifySameOriginHeader, async (req: Request, res: Response) => {
    res.setHeader('Cache-Control', 'no-store');
    const body = (req.body ?? {}) as { requireExistingDb?: unknown };
    const args = [...buildVerifyLauncherBaseArgs(), '--start-brain', '--json'];
    if (body.requireExistingDb === true) {
      args.push('--require-existing-db');
    }
    try {
      const startRes = await runPython(rootDir, args, { timeoutMs: 30_000 });
      if (startRes.timedOut) {
        res.status(504).json({ ok: false, error: 'Timed out starting BotBrain.' });
        return;
      }
      const parsed = tryParseJsonObject(startRes.stdout);
      if (!parsed) {
        res.status(500).json({ ok: false, error: 'Failed to parse BotBrain startup response.' });
        return;
      }
      res.status(parsed.ok ? 200 : 409).json(parsed);
    } catch {
      res.status(500).json({ ok: false, error: 'Failed to start BotBrain process.' });
    }
  });

  app.post('/api/ops/brain/stop', verifySameOriginHeader, async (_req: Request, res: Response) => {
    res.setHeader('Cache-Control', 'no-store');
    try {
      const stopRes = await runPython(
        rootDir,
        [...buildVerifyLauncherBaseArgs(), '--stop-brain', '--json'],
        { timeoutMs: 20_000 }
      );
      if (stopRes.timedOut) {
        res.status(504).json({ ok: false, error: 'Timed out stopping BotBrain.' });
        return;
      }
      const parsed = tryParseJsonObject(stopRes.stdout);
      if (!parsed) {
        res.status(500).json({ ok: false, error: 'Failed to parse BotBrain shutdown response.' });
        return;
      }
      res.status(parsed.ok ? 200 : 409).json(parsed);
    } catch {
      res.status(500).json({ ok: false, error: 'Failed to stop BotBrain process.' });
    }
  });

  app.post('/api/ops/control', verifySameOriginHeader, async (req: Request, res: Response) => {
    res.setHeader('Cache-Control', 'no-store');
    const validated = validateControlPayload(req.body);
    if (!validated.ok) {
      res.status(400).json({ ok: false, error: validated.error });
      return;
    }

    const bridge = resolveBridgeSettings(rootDir);
    const effectivePort = portOverride ?? bridge.port;
    const url = buildLocalBrainUrl(effectivePort, '/bridge/control');

    try {
      const headers: Record<string, string> = {
        'Content-Type': 'application/json',
        Accept: 'application/json',
      };
      if (bridge.bridgeToken) {
        headers['X-Bridge-Token'] = bridge.bridgeToken;
      }
      const upstream = await fetch(url, {
        method: 'POST',
        headers,
        body: JSON.stringify({
          action: validated.action,
          ...(validated.mode ? { mode: validated.mode } : {}),
          ...(validated.reason ? { reason: validated.reason } : {}),
          ...(validated.confirm ? { confirm: validated.confirm } : {}),
        }),
        signal: AbortSignal.timeout(8_000),
      });
      const text = await upstream.text();
      const parsed = tryParseJsonObject(text) ?? { ok: upstream.ok, raw_status: upstream.status };
      res.status(upstream.status).json(parsed);
    } catch {
      res.status(503).json({
        ok: false,
        error: 'brain_offline_or_failed',
        message: `BotBrain is offline or unreachable on 127.0.0.1:${effectivePort}.`,
      });
    }
  });

  app.post('/api/ops/character/select', verifySameOriginHeader, async (req: Request, res: Response) => {
    res.setHeader('Cache-Control', 'no-store');
    const body = (req.body ?? {}) as { characterId?: unknown };
    const validatedId = resolveValidatedProfileId(profilesPath, body.characterId);
    if (!validatedId || validatedId === 'research') {
      res.status(400).json({ ok: false, error: 'Unknown or invalid character profile ID.' });
      return;
    }

    try {
      const runtimeRes = await runPython(
        rootDir,
        [...buildVerifyLauncherBaseArgs(), '--brain-status', '--json'],
        { timeoutMs: 12_000 }
      );
      const runtime =
        !runtimeRes.timedOut && runtimeRes.code === 0 ? tryParseJsonObject(runtimeRes.stdout) : null;
      const brainObj =
        runtime && typeof runtime.brain === 'object' && runtime.brain !== null
          ? (runtime.brain as Record<string, unknown>)
          : null;
      const brainStatusObj =
        brainObj && typeof brainObj.status === 'object' && brainObj.status !== null
          ? (brainObj.status as Record<string, unknown>)
          : null;
      const overallState = typeof runtime?.overall_state === 'string' ? runtime.overall_state : '';
      if (
        overallState === 'running' ||
        overallState === 'verifying' ||
        brainStatusObj?.bridge_connected === true
      ) {
        res.status(409).json({
          ok: false,
          error: 'Disconnect Mudlet and stop active bot runs before switching the active character profile.',
        });
        return;
      }

      const switchScript = [
        'import json, sys',
        'from dod_bot_pkg.config import switch_active_character_profile',
        'res = switch_active_character_profile(sys.argv[1], sys.argv[2])',
        'print(json.dumps(res))',
      ].join('\n');

      const swRes = await runPython(rootDir, ['-c', switchScript, profilesPath, validatedId], {
        timeoutMs: 12_000,
      });
      if (swRes.timedOut || swRes.code !== 0) {
        res.status(400).json({
          ok: false,
          error: 'Refused switching active character profile.',
        });
        return;
      }
      const parsed = tryParseJsonObject(swRes.stdout);
      if (!parsed) {
        res.status(500).json({ ok: false, error: 'Invalid response while switching active character.' });
        return;
      }
      res.json({ ok: true, ...parsed });
    } catch {
      res.status(500).json({ ok: false, error: 'Failed to switch active character profile.' });
    }
  });

  app.post('/api/ops/replay-sim', verifySameOriginHeader, async (_req: Request, res: Response) => {
    res.setHeader('Cache-Control', 'no-store');
    try {
      const simRes = await runPython(
        rootDir,
        [...buildVerifyLauncherBaseArgs(), '--replay-sim-only', '--json'],
        { timeoutMs: 60_000 }
      );
      if (simRes.timedOut) {
        res.status(504).json({ ok: false, error: 'Offline replay/simulation timed out.' });
        return;
      }
      const parsed = tryParseJsonObject(simRes.stdout);
      if (!parsed) {
        res.status(500).json({ ok: false, error: 'Failed to parse offline replay/simulation output.' });
        return;
      }
      res.status(parsed.ok ? 200 : 500).json(parsed);
    } catch {
      res.status(500).json({ ok: false, error: 'Failed to execute offline replay/simulation suite.' });
    }
  });

  app.post('/api/credentials/recover', verifySameOriginHeader, async (req: Request, res: Response) => {
    res.setHeader('Cache-Control', 'no-store');
    const body = (req.body ?? {}) as { characterId?: unknown; password?: unknown };
    const validatedId = resolveValidatedProfileId(profilesPath, body.characterId);
    if (!validatedId) {
      res.status(400).json({ error: 'Unknown or invalid character profile ID.' });
      return;
    }

    const rawPw = body.password;
    body.password = undefined;
    if (typeof rawPw !== 'string' || rawPw.length === 0 || rawPw.length > 256) {
      res.status(400).json({ error: 'A valid non-empty password (max 256 chars) is required.' });
      return;
    }
    if (/[\r\n\0]/.test(rawPw)) {
      res.status(400).json({ error: 'Password must not contain newline or null characters.' });
      return;
    }

    try {
      const cmdRes = await runPython(
        rootDir,
        [
          ...buildDevResearchBaseArgs(),
          '--character',
          validatedId,
          '--recover-credentials',
          '--password-stdin',
        ],
        {
          stdinText: `${rawPw}\n`,
          timeoutMs: 20_000,
        }
      );

      if (cmdRes.timedOut || cmdRes.code !== 0) {
        res.status(400).json({ error: 'Credential storage failed validation.' });
        return;
      }

      const parsed = tryParseJsonObject(cmdRes.stdout);
      if (!parsed) {
        res.status(500).json({ error: 'Malformed credential storage output.' });
        return;
      }
      res.json({
        ok: true,
        profile_id: parsed.profile_id,
        char_name: parsed.char_name,
        credentials_saved: parsed.credentials_saved,
        file_mode: parsed.file_mode,
        active_character_preserved: parsed.active_character_preserved,
        research_character: parsed.research_character,
        validation_after: parsed.validation_after,
        readiness_after: parsed.readiness_after,
      });
    } catch {
      res.status(500).json({ error: 'Failed to store local credentials.' });
    }
  });

  app.post('/api/live/inspect-readonly', verifySameOriginHeader, async (req: Request, res: Response) => {
    res.setHeader('Cache-Control', 'no-store');
    const body = (req.body ?? {}) as { characterId?: unknown };
    const validatedId = resolveValidatedProfileId(profilesPath, body.characterId);
    if (!validatedId) {
      res.status(400).json({ error: 'Unknown or invalid character profile ID.' });
      return;
    }

    try {
      const cmdRes = await runPython(
        rootDir,
        [...buildDevResearchBaseArgs(), '--character', validatedId, '--inspect-readonly'],
        { timeoutMs: 65_000 }
      );
      if (cmdRes.timedOut) {
        res.status(504).json({ error: 'Live MUD inspection timed out after 65s.' });
        return;
      }
      if (cmdRes.code !== 0 || !cmdRes.stdout.trim()) {
        res.status(500).json({ error: 'Live read-only inspection process failed.' });
        return;
      }
      const parsed = tryParseJsonObject(cmdRes.stdout);
      if (!parsed) {
        res.status(500).json({ error: 'Malformed live inspection output.' });
        return;
      }
      res.json(parsed);
    } catch {
      res.status(500).json({ error: 'Failed to run live read-only inspection.' });
    }
  });

  app.get('/api/drive/files', async (req: Request, res: Response) => {
    res.setHeader('Cache-Control', 'no-store');
    const token = extractBearerToken(req.get('authorization'));
    if (!token) {
      res.status(401).json({ ok: false, files: [], error: 'Missing Google Drive authorization token.' });
      return;
    }

    let targetDbPath: string;
    try {
      targetDbPath = resolveSafeTargetDbPath(rootDir, dbPathOverride);
    } catch {
      res.status(400).json({ ok: false, files: [], error: 'Unsafe target database path configuration.' });
      return;
    }

    const qParam = typeof req.query.q === 'string' ? req.query.q : '';
    const driveQuery = buildDriveSearchQuery(qParam);
    const url = new URL('https://www.googleapis.com/drive/v3/files');
    url.searchParams.set('q', driveQuery);
    url.searchParams.set('orderBy', 'modifiedTime desc');
    url.searchParams.set('pageSize', '50');
    url.searchParams.set('supportsAllDrives', 'true');
    url.searchParams.set('includeItemsFromAllDrives', 'true');
    url.searchParams.set(
      'fields',
      'files(id,name,mimeType,size,modifiedTime,parents,md5Checksum)'
    );

    try {
      const upstream = await fetch(url.toString(), {
        method: 'GET',
        headers: {
          Authorization: `Bearer ${token}`,
          Accept: 'application/json',
        },
        signal: AbortSignal.timeout(15_000),
      });

      const rawText = await upstream.text();
      const parsed = tryParseJsonObject(rawText);
      if (upstream.status === 401 || upstream.status === 403) {
        const msg =
          parsed && typeof parsed.error === 'object' && parsed.error !== null
            ? String((parsed.error as { message?: unknown }).message ?? 'Google Drive authorization expired or insufficient permissions.')
            : 'Google Drive authorization expired or insufficient permissions.';
        res.status(401).json({ ok: false, files: [], error: msg });
        return;
      }
      if (!upstream.ok) {
        res.status(502).json({ ok: false, files: [], error: 'Failed querying Google Drive files.' });
        return;
      }

      const rawFiles = Array.isArray(parsed?.files) ? parsed.files : [];
      const files = rawFiles
        .filter((f): f is Record<string, unknown> => Boolean(f && typeof f === 'object'))
        .map((f) => {
          const name = String(f.name ?? '');
          const sizeNum = f.size !== undefined && f.size !== null ? Number(f.size) : null;
          return {
            id: String(f.id ?? ''),
            name,
            mimeType: String(f.mimeType ?? ''),
            sizeBytes: Number.isFinite(sizeNum) ? sizeNum : null,
            modifiedTime: typeof f.modifiedTime === 'string' ? f.modifiedTime : null,
            parents: Array.isArray(f.parents) ? f.parents.map((p) => String(p)) : [],
            md5Checksum: typeof f.md5Checksum === 'string' ? f.md5Checksum : null,
            kind: classifyDriveFileKind(name),
          };
        })
        .filter((f) => f.id.length > 0 && f.name.length > 0);

      res.json({
        ok: true,
        files,
        targetDbExists: fs.existsSync(targetDbPath),
        targetDbPath,
      });
    } catch {
      res.status(502).json({ ok: false, files: [], error: 'Network error reaching Google Drive API.' });
    }
  });

  app.post('/api/drive/import', verifySameOriginHeader, async (req: Request, res: Response) => {
    res.setHeader('Cache-Control', 'no-store');
    const token = extractBearerToken(req.get('authorization'));
    if (!token) {
      res.status(401).json({ ok: false, error: 'Missing Google Drive authorization token.' });
      return;
    }

    const validated = validateDriveImportPayload(req.body);
    if (!validated.ok) {
      res.status(400).json({ ok: false, error: validated.error });
      return;
    }

    let targetDbPath: string;
    try {
      targetDbPath = resolveSafeTargetDbPath(rootDir, dbPathOverride);
    } catch {
      res.status(400).json({ ok: false, error: 'Unsafe target database path configuration.' });
      return;
    }

    const { fileId, fileName, walFileId, shmFileId, overwriteConfirmed } = validated.payload;
    const targetExists = fs.existsSync(targetDbPath);
    if (targetExists && !overwriteConfirmed) {
      res.status(409).json({
        ok: false,
        requiresOverwriteConfirmation: true,
        error: `Existing database detected at ${path.basename(targetDbPath)}. Explicit confirmation is required to back up and replace it.`,
      });
      return;
    }

    const downloadDriveMediaToFile = async (id: string, destPath: string): Promise<number> => {
      const metaUrl = buildDriveFileUrl(id, {
        fields: 'id,name,size,mimeType',
        supportsAllDrives: 'true',
      });
      const metaRes = await fetch(metaUrl, {
        headers: { Authorization: `Bearer ${token}`, Accept: 'application/json' },
        signal: AbortSignal.timeout(15_000),
      });
      if (metaRes.status === 401 || metaRes.status === 403) {
        throw new Error('DRIVE_UNAUTHORIZED');
      }
      if (!metaRes.ok) {
        throw new Error(`Failed to fetch Drive metadata (${metaRes.status}).`);
      }
      const metaJson = tryParseJsonObject(await metaRes.text());
      const declaredSize = metaJson?.size !== undefined ? Number(metaJson.size) : 0;
      if (Number.isFinite(declaredSize) && declaredSize > MAX_DRIVE_DOWNLOAD_BYTES) {
        throw new Error('Selected Drive file exceeds the 512 MiB safety limit.');
      }

      const mediaUrl = buildDriveFileUrl(id, {
        alt: 'media',
        supportsAllDrives: 'true',
      });
      const mediaRes = await fetch(mediaUrl, {
        headers: { Authorization: `Bearer ${token}` },
        signal: AbortSignal.timeout(120_000),
      });
      if (mediaRes.status === 401 || mediaRes.status === 403) {
        throw new Error('DRIVE_UNAUTHORIZED');
      }
      if (!mediaRes.ok || !mediaRes.body) {
        throw new Error(`Failed downloading file from Google Drive (${mediaRes.status}).`);
      }

      let bytesWritten = 0;
      const nodeStream = Readable.fromWeb(mediaRes.body as unknown as import('node:stream/web').ReadableStream);
      nodeStream.on('data', (chunk: Buffer) => {
        bytesWritten += chunk.length;
        if (bytesWritten > MAX_DRIVE_DOWNLOAD_BYTES) {
          nodeStream.destroy(new Error('Downloaded stream exceeded 512 MiB safety limit.'));
        }
      });
      await pipeline(nodeStream, fs.createWriteStream(destPath));
      return bytesWritten;
    };

    const stagingDir = fs.mkdtempSync(path.join(os.tmpdir(), 'dod-drive-stage-'));
    try {
      const primaryKind = classifyDriveFileKind(fileName);
      let stagedDbPath = path.join(stagingDir, 'dod_master.db');
      let stagedWalPath: string | null = null;
      let stagedShmPath: string | null = null;

      if (primaryKind === 'archive') {
        const archivePath = path.join(stagingDir, 'upload.zip');
        await downloadDriveMediaToFile(fileId, archivePath);
        const extractDir = path.join(stagingDir, 'extracted');
        const verifyRes = await runPython(
          rootDir,
          [
            '-B',
            '-m',
            'dod_bot_pkg.db_import_verify',
            '--extract-zip',
            archivePath,
            extractDir,
            '--consolidate-wal',
          ],
          { timeoutMs: 45_000 }
        );
        const parsedVerify = tryParseJsonObject(verifyRes.stdout);
        if (verifyRes.timedOut || verifyRes.code !== 0 || !parsedVerify?.ok) {
          res.status(422).json({
            ok: false,
            error: String(parsedVerify?.error ?? 'Archive verification failed.'),
          });
          return;
        }
        const extracted = parsedVerify.extracted as {
          db_path?: string;
          wal_path?: string | null;
          shm_path?: string | null;
        };
        stagedDbPath = String(extracted.db_path ?? path.join(extractDir, 'dod_master.db'));
        stagedWalPath = extracted.wal_path && fs.existsSync(String(extracted.wal_path))
          ? String(extracted.wal_path)
          : null;
        stagedShmPath = extracted.shm_path && fs.existsSync(String(extracted.shm_path))
          ? String(extracted.shm_path)
          : null;
      } else {
        await downloadDriveMediaToFile(fileId, stagedDbPath);
        if (walFileId) {
          stagedWalPath = `${stagedDbPath}-wal`;
          await downloadDriveMediaToFile(walFileId, stagedWalPath);
        }
        if (shmFileId) {
          stagedShmPath = `${stagedDbPath}-shm`;
          await downloadDriveMediaToFile(shmFileId, stagedShmPath);
        }
      }

      const verifyStaged = await runPython(
        rootDir,
        ['-B', '-m', 'dod_bot_pkg.db_import_verify', '--verify-staged', stagedDbPath, '--consolidate-wal'],
        { timeoutMs: 45_000 }
      );
      if (stagedWalPath && !fs.existsSync(stagedWalPath)) {
        stagedWalPath = null;
      }
      if (stagedShmPath && !fs.existsSync(stagedShmPath)) {
        stagedShmPath = null;
      }
      const parsedVerification = tryParseJsonObject(verifyStaged.stdout);
      if (verifyStaged.timedOut || verifyStaged.code !== 0 || !parsedVerification?.ok) {
        res.status(422).json({
          ok: false,
          error: String(parsedVerification?.error ?? 'SQLite read-only verification failed.'),
          verification: parsedVerification ?? undefined,
        });
        return;
      }

      let backupPath: string | null = null;
      if (targetExists) {
        const backupsDir = path.resolve(rootDir, 'backups');
        fs.mkdirSync(backupsDir, { recursive: true });
        const stamp = new Date().toISOString().replace(/[:.]/g, '-');
        backupPath = path.resolve(backupsDir, `${path.basename(targetDbPath)}.pre_import_${stamp}.db`);
        if (!backupPath.startsWith(backupsDir + path.sep)) {
          throw new Error('Unsafe backup path rejected.');
        }
        fs.copyFileSync(targetDbPath, backupPath);
        if (fs.existsSync(`${targetDbPath}-wal`)) {
          fs.copyFileSync(`${targetDbPath}-wal`, `${backupPath}-wal`);
        }
        if (fs.existsSync(`${targetDbPath}-shm`)) {
          fs.copyFileSync(`${targetDbPath}-shm`, `${backupPath}-shm`);
        }
      }

      fs.mkdirSync(path.dirname(targetDbPath), { recursive: true });
      const tmpDestPath = `${targetDbPath}.tmp_import_${process.pid}`;
      fs.copyFileSync(stagedDbPath, tmpDestPath);
      fs.renameSync(tmpDestPath, targetDbPath);

      let walCopied = false;
      let shmCopied = false;
      if (stagedWalPath && fs.existsSync(stagedWalPath)) {
        const tmpWal = `${targetDbPath}-wal.tmp_import_${process.pid}`;
        fs.copyFileSync(stagedWalPath, tmpWal);
        fs.renameSync(tmpWal, `${targetDbPath}-wal`);
        walCopied = true;
      } else if (fs.existsSync(`${targetDbPath}-wal`)) {
        fs.unlinkSync(`${targetDbPath}-wal`);
      }

      if (stagedShmPath && fs.existsSync(stagedShmPath)) {
        const tmpShm = `${targetDbPath}-shm.tmp_import_${process.pid}`;
        fs.copyFileSync(stagedShmPath, tmpShm);
        fs.renameSync(tmpShm, `${targetDbPath}-shm`);
        shmCopied = true;
      } else if (fs.existsSync(`${targetDbPath}-shm`)) {
        fs.unlinkSync(`${targetDbPath}-shm`);
      }

      const finalVerify = await runPython(
        rootDir,
        ['-B', '-m', 'dod_bot_pkg.db_import_verify', '--verify-staged', targetDbPath],
        { timeoutMs: 45_000 }
      );
      const finalVerification = tryParseJsonObject(finalVerify.stdout);
      if (finalVerify.timedOut || finalVerify.code !== 0 || !finalVerification?.ok) {
        const verifyError = String(
          finalVerification?.error ??
            (finalVerify.timedOut
              ? 'Final database verification timed out.'
              : `Final database verification exited with code ${finalVerify.code}.`)
        );
        let rollbackDescription = 'new database removed';
        let rollbackError: string | null = null;
        try {
          if (backupPath && fs.existsSync(backupPath)) {
            const restoreTmpPath = `${targetDbPath}.tmp_restore_${process.pid}`;
            fs.copyFileSync(backupPath, restoreTmpPath);
            if (fs.existsSync(targetDbPath)) {
              fs.unlinkSync(targetDbPath);
            }
            fs.renameSync(restoreTmpPath, targetDbPath);
            for (const suffix of ['-wal', '-shm']) {
              const backupSidecarPath = `${backupPath}${suffix}`;
              const targetSidecarPath = `${targetDbPath}${suffix}`;
              if (fs.existsSync(backupSidecarPath)) {
                const restoreSidecarTmp = `${targetSidecarPath}.tmp_restore_${process.pid}`;
                fs.copyFileSync(backupSidecarPath, restoreSidecarTmp);
                if (fs.existsSync(targetSidecarPath)) {
                  fs.unlinkSync(targetSidecarPath);
                }
                fs.renameSync(restoreSidecarTmp, targetSidecarPath);
              } else if (fs.existsSync(targetSidecarPath)) {
                fs.unlinkSync(targetSidecarPath);
              }
            }
            rollbackDescription = 'previous database and available SQLite sidecars restored';
          } else {
            for (const candidate of [targetDbPath, `${targetDbPath}-wal`, `${targetDbPath}-shm`]) {
              if (fs.existsSync(candidate)) {
                fs.unlinkSync(candidate);
              }
            }
          }
        } catch (rollbackErr) {
          rollbackError = rollbackErr instanceof Error ? rollbackErr.message : String(rollbackErr);
        }
        res.status(rollbackError ? 500 : 422).json({
          ok: false,
          error: rollbackError
            ? `Final database verification failed: ${verifyError}. Automatic rollback failed: ${rollbackError}. Preserve backup at ${backupPath ?? 'unavailable'} and do not start BotBrain.`
            : `Final database verification failed: ${verifyError}. ${rollbackDescription}.`,
          backupPath,
          verification: finalVerification ?? undefined,
        });
        return;
      }

      res.json({
        ok: true,
        targetDbPath,
        backupPath,
        sha256: finalVerification.sha256,
        sizeBytes: finalVerification.size_bytes,
        walCopied,
        shmCopied,
        verification: finalVerification,
      });
    } catch (err) {
      const msg = err instanceof Error ? err.message : 'Failed importing database from Google Drive.';
      if (msg === 'DRIVE_UNAUTHORIZED') {
        res.status(401).json({ ok: false, error: 'Google Drive session expired. Please sign in again.' });
        return;
      }
      res.status(500).json({ ok: false, error: msg });
    } finally {
      fs.rmSync(stagingDir, { recursive: true, force: true });
    }
  });

  return app;
}

async function startServer(): Promise<void> {
  const app = createWorkbenchApp();

  if (process.env.NODE_ENV !== 'production') {
    const { createServer: createViteServer } = await import('vite');
    const vite = await createViteServer({
      server: { middlewareMode: true },
      appType: 'spa',
    });
    app.use(vite.middlewares);
  } else {
    const distDir = path.resolve(DEFAULT_ROOT_DIR, 'dist');
    app.use(express.static(distDir));
    app.get('*', (_req: Request, res: Response) => {
      res.sendFile(path.join(distDir, 'index.html'));
    });
  }

  app.listen(PORT, HOST, () => {
    console.log(`Dawn of Demise Workbench listening on http://${HOST}:${PORT}`);
  });
}

if (process.argv[1] && path.resolve(process.argv[1]) === __filename) {
  void startServer();
}
