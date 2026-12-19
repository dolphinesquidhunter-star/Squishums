import { spawn } from 'node:child_process';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import express, { type Express, type Request, type Response } from 'express';
import {
  PROFILE_ID_RE,
  SUPPORTED_OPERATING_MODES,
  buildLocalBrainUrl,
  normalizeOperationalState,
  resolveBridgeSettings,
  validateControlPayload,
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
