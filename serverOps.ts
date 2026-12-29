import fs from 'node:fs';
import path from 'node:path';
import type { NextFunction, Request, Response } from 'express';

export const PROFILE_ID_RE = /^[a-z0-9_]{1,40}$/;

export const ALLOWED_CONTROL_ACTIONS = [
  'botstop',
  'botstart',
  'botstatus',
  'restore_prompt',
  'disconnect_mudlet',
  'set_mode',
] as const;

export type ControlAction = (typeof ALLOWED_CONTROL_ACTIONS)[number];

export const ALLOWED_BRAIN_MODES = [
  'mudlet_gameplay',
  'autonomous_verification',
  'dev_research',
] as const;

export type BrainOperatingMode = (typeof ALLOWED_BRAIN_MODES)[number];

export type OperationalStateId =
  | 'brain_offline_or_failed'
  | 'db_unavailable'
  | 'bridge_disconnected'
  | 'game_disconnected'
  | 'bot_stopped'
  | 'verifying'
  | 'paused_stuck'
  | 'running';

export interface OperationalStateMeta {
  id: OperationalStateId;
  label: string;
  severity: 'ok' | 'warn' | 'error' | 'idle';
  summary: string;
}

export const OPERATIONAL_STATE_CATALOG: Record<OperationalStateId, OperationalStateMeta> = {
  brain_offline_or_failed: {
    id: 'brain_offline_or_failed',
    label: 'Brain Offline',
    severity: 'idle',
    summary: 'Python BotBrain is not listening on localhost. Start Brain before connecting Mudlet.',
  },
  db_unavailable: {
    id: 'db_unavailable',
    label: 'DB Unavailable',
    severity: 'error',
    summary: 'SQLite database is missing, locked, or failed PRAGMA quick_check.',
  },
  bridge_disconnected: {
    id: 'bridge_disconnected',
    label: 'Bridge Disconnected',
    severity: 'warn',
    summary: 'BotBrain is running on localhost, waiting for Mudlet (#botconnect).',
  },
  game_disconnected: {
    id: 'game_disconnected',
    label: 'Game Disconnected',
    severity: 'warn',
    summary: 'Mudlet bridge is connected, but the character is not logged into Dawn of Demise.',
  },
  bot_stopped: {
    id: 'bot_stopped',
    label: 'Bot Stopped (#botstop)',
    severity: 'warn',
    summary: 'Kill switch or manual stop is active; CommandGate will not transmit autonomous commands.',
  },
  verifying: {
    id: 'verifying',
    label: 'Verifying',
    severity: 'ok',
    summary: 'Autonomous verification suite (#botverify) is actively running.',
  },
  paused_stuck: {
    id: 'paused_stuck',
    label: 'Paused / Stuck',
    severity: 'warn',
    summary: 'Autonomous orchestrator paused on stuck guard or blocked state.',
  },
  running: {
    id: 'running',
    label: 'Autonomous Running',
    severity: 'ok',
    summary: 'BotBrain, Mudlet bridge, and MUD login are active and autonomous play is running.',
  },
};

export interface SupportedOperatingModeMeta {
  id: 'mudlet_gameplay' | 'autonomous_verification' | 'dev_research' | 'readonly_inspect' | 'offline_replay_sim';
  label: string;
  requires_mudlet: boolean;
  requires_brain: boolean;
  mutates_mud: boolean;
  description: string;
}

export const SUPPORTED_OPERATING_MODES: SupportedOperatingModeMeta[] = [
  {
    id: 'mudlet_gameplay',
    label: 'Mudlet Autonomous Gameplay',
    requires_mudlet: true,
    requires_brain: true,
    mutates_mud: true,
    description: 'Primary autonomous gameplay through Mudlet 5.0.2, BotBrain, and CommandGate.',
  },
  {
    id: 'autonomous_verification',
    label: 'Autonomous Verification (#botverify)',
    requires_mudlet: false,
    requires_brain: true,
    mutates_mud: false,
    description: 'Runs local/bridge verification tests; live MUD test cases stay BLOCKED until Mudlet connects.',
  },
  {
    id: 'dev_research',
    label: 'Phase 1 Direct Telnet Research',
    requires_mudlet: false,
    requires_brain: true,
    mutates_mud: true,
    description: 'Direct Telnet inspection/research phase; locked out automatically once Mudlet gameplay locks.',
  },
  {
    id: 'readonly_inspect',
    label: 'Read-Only Character & DB Inspect',
    requires_mudlet: false,
    requires_brain: false,
    mutates_mud: false,
    description: 'Non-mutating SQLite snapshot and read-only score/look/where/quests check.',
  },
  {
    id: 'offline_replay_sim',
    label: 'Offline Replay & Simulation Sandbox',
    requires_mudlet: false,
    requires_brain: false,
    mutates_mud: false,
    description: '100% isolated offline Telnet capture replay and closed-loop simulation scenarios.',
  },
];

export function parseEnvFileValues(envPath: string): Record<string, string> {
  const out: Record<string, string> = {};
  if (!fs.existsSync(envPath)) {
    return out;
  }
  try {
    const raw = fs.readFileSync(envPath, 'utf8');
    for (const rawLine of raw.split(/\r?\n/)) {
      const line = rawLine.trim();
      if (!line || line.startsWith('#')) {
        continue;
      }
      const eq = line.indexOf('=');
      if (eq <= 0) {
        continue;
      }
      const key = line.slice(0, eq).trim();
      let val = line.slice(eq + 1).trim();
      if (
        (val.startsWith('"') && val.endsWith('"') && val.length >= 2) ||
        (val.startsWith("'") && val.endsWith("'") && val.length >= 2)
      ) {
        val = val.slice(1, -1);
      }
      if (key) {
        out[key] = val;
      }
    }
  } catch {
    // Ignore unreadable .env; defaults apply safely
  }
  return out;
}

export function resolveBridgeSettings(
  rootDir: string,
  env: NodeJS.ProcessEnv = process.env
): { host: '127.0.0.1'; port: number; bridgeToken: string; authConfigured: boolean } {
  const fileVals = parseEnvFileValues(path.join(rootDir, '.env'));
  const rawPort = String(env.DOD_BRIDGE_PORT ?? fileVals.DOD_BRIDGE_PORT ?? '4765').trim();
  const parsedPort = Number.parseInt(rawPort, 10);
  const port = Number.isInteger(parsedPort) && parsedPort >= 1 && parsedPort <= 65535 ? parsedPort : 4765;
  const bridgeToken = String(env.DOD_BRIDGE_TOKEN ?? fileVals.DOD_BRIDGE_TOKEN ?? '').trim();
  return {
    host: '127.0.0.1',
    port,
    bridgeToken,
    authConfigured: bridgeToken.length > 0,
  };
}

export function buildLocalBrainUrl(port: number, endpointPath: string): string {
  if (!Number.isInteger(port) || port < 1 || port > 65535) {
    throw new Error('Invalid Brain port.');
  }
  const allowedPaths = new Set(['/bridge/health', '/bridge/status', '/bridge/control']);
  if (!allowedPaths.has(endpointPath)) {
    throw new Error('Disallowed Brain endpoint path.');
  }
  return `http://127.0.0.1:${port}${endpointPath}`;
}

export function validateControlPayload(
  rawBody: unknown
):
  | {
      ok: true;
      action: ControlAction;
      mode?: BrainOperatingMode;
      reason?: string;
      confirm?: string;
    }
  | { ok: false; error: string } {
  if (!rawBody || typeof rawBody !== 'object') {
    return { ok: false, error: 'Request body must be a JSON object.' };
  }
  const body = rawBody as Record<string, unknown>;
  const rawAction = typeof body.action === 'string' ? body.action.trim().toLowerCase() : '';
  if (!ALLOWED_CONTROL_ACTIONS.includes(rawAction as ControlAction)) {
    return { ok: false, error: 'Unsupported control action.' };
  }
  const action = rawAction as ControlAction;

  let mode: BrainOperatingMode | undefined;
  if (action === 'set_mode') {
    const rawMode = typeof body.mode === 'string' ? body.mode.trim().toLowerCase() : '';
    if (!ALLOWED_BRAIN_MODES.includes(rawMode as BrainOperatingMode)) {
      return {
        ok: false,
        error: 'Unsupported Brain operating mode. Choose mudlet_gameplay, autonomous_verification, or dev_research.',
      };
    }
    mode = rawMode as BrainOperatingMode;
  }

  let reason: string | undefined;
  if (typeof body.reason === 'string' && body.reason.trim()) {
    reason = body.reason.trim().slice(0, 120);
  }

  let confirm: string | undefined;
  if (typeof body.confirm === 'string' && body.confirm.trim()) {
    confirm = body.confirm.trim().slice(0, 120);
  }

  return { ok: true, action, mode, reason, confirm };
}

export function normalizeOperationalState(rawState: unknown): OperationalStateMeta {
  const key = typeof rawState === 'string' ? rawState.trim() : '';
  if (key in OPERATIONAL_STATE_CATALOG) {
    return OPERATIONAL_STATE_CATALOG[key as OperationalStateId];
  }
  return OPERATIONAL_STATE_CATALOG.brain_offline_or_failed;
}

export function verifySameOriginHeader(req: Request, res: Response, next: NextFunction): void {
  const xrw = req.get('x-requested-with');
  if (xrw !== 'DoD-Workbench') {
    res.status(403).json({ error: 'Missing required X-Requested-With header.' });
    return;
  }
  const origin = req.get('origin');
  const host = req.get('host');
  if (origin && host) {
    try {
      const originUrl = new URL(origin);
      if (originUrl.host !== host) {
        res.status(403).json({ error: 'Cross-origin operational requests are forbidden.' });
        return;
      }
    } catch {
      res.status(403).json({ error: 'Invalid request origin.' });
      return;
    }
  }
  next();
}

const UNBUNDLED_ASSET_REF_RE = /\/src\/assets\/([^\s"'`<>\\)]+)/g;

function walkFilesRecursively(dirPath: string): string[] {
  if (!fs.existsSync(dirPath)) {
    return [];
  }
  const out: string[] = [];
  for (const entry of fs.readdirSync(dirPath, { withFileTypes: true })) {
    const full = path.join(dirPath, entry.name);
    if (entry.isDirectory()) {
      out.push(...walkFilesRecursively(full));
    } else if (entry.isFile()) {
      out.push(full);
    }
  }
  return out;
}

export function collectUnbundledAssetRefs(distDir: string): string[] {
  const refs = new Set<string>();
  const textExts = new Set(['.html', '.js', '.mjs', '.css', '.json']);
  for (const filePath of walkFilesRecursively(distDir)) {
    if (!textExts.has(path.extname(filePath).toLowerCase())) {
      continue;
    }
    const content = fs.readFileSync(filePath, 'utf8');
    let match: RegExpExecArray | null;
    UNBUNDLED_ASSET_REF_RE.lastIndex = 0;
    while ((match = UNBUNDLED_ASSET_REF_RE.exec(content)) !== null) {
      const cleanRel = match[1].replace(/[?#].*$/, '').trim();
      if (cleanRel) {
        refs.add(cleanRel);
      }
    }
  }
  return Array.from(refs).sort();
}

export function syncAndValidateUnbundledAssets(
  rootDir: string,
  distDir: string,
  options?: { warn?: (msg: string) => void }
): {
  srcAssetsExists: boolean;
  copiedCount: number;
  referencedAssets: string[];
  missingAssets: string[];
  warning?: string;
} {
  const warnFn = options?.warn ?? ((msg: string) => console.warn(msg));
  const srcAssets = path.resolve(rootDir, 'src', 'assets');
  const distAssets = path.resolve(distDir, 'src', 'assets');
  const distExists = fs.existsSync(distDir);
  const srcAssetsExists = fs.existsSync(srcAssets);
  let copiedCount = 0;
  let warning: string | undefined;

  if (!distExists) {
    throw new Error(`[copy-unbundled-src-assets] Build output directory missing: ${distDir}`);
  }

  if (srcAssetsExists) {
    const srcFiles = walkFilesRecursively(srcAssets);
    fs.cpSync(srcAssets, distAssets, { recursive: true, force: true });
    for (const srcFile of srcFiles) {
      const rel = path.relative(srcAssets, srcFile);
      const dstFile = path.join(distAssets, rel);
      if (!fs.existsSync(dstFile) || !fs.statSync(dstFile).isFile()) {
        throw new Error(`[copy-unbundled-src-assets] Incomplete asset copy: missing ${dstFile}`);
      }
      copiedCount += 1;
    }
  } else {
    warning = `[copy-unbundled-src-assets] Optional asset directory absent at ${srcAssets}; skipping copy.`;
    warnFn(warning);
  }

  const referencedAssets = collectUnbundledAssetRefs(distDir);
  const missingAssets: string[] = [];
  for (const rel of referencedAssets) {
    const expectedPath = path.resolve(distAssets, rel);
    if (!expectedPath.startsWith(distAssets + path.sep) && expectedPath !== distAssets) {
      missingAssets.push(rel);
      continue;
    }
    if (!fs.existsSync(expectedPath) || !fs.statSync(expectedPath).isFile()) {
      missingAssets.push(rel);
    }
  }

  if (missingAssets.length > 0) {
    throw new Error(
      `[copy-unbundled-src-assets] Missing referenced production assets under /src/assets/: ${missingAssets.join(', ')}`
    );
  }

  return {
    srcAssetsExists,
    copiedCount,
    referencedAssets,
    missingAssets,
    warning,
  };
}

export const DRIVE_FILE_ID_RE = /^[A-Za-z0-9_-]{8,128}$/;
export const MAX_DRIVE_DOWNLOAD_BYTES = 512 * 1024 * 1024;

export function extractBearerToken(authorizationHeader: unknown): string | null {
  if (typeof authorizationHeader !== 'string') {
    return null;
  }
  const match = /^\s*Bearer\s+([A-Za-z0-9._~+/-]+=*)\s*$/i.exec(authorizationHeader);
  if (!match) {
    return null;
  }
  const token = match[1].trim();
  if (token.length < 16 || token.length > 4096) {
    return null;
  }
  return token;
}

export function buildDriveSearchQuery(rawQuery?: string): string {
  const cleaned = typeof rawQuery === 'string' ? rawQuery.trim().slice(0, 80) : '';
  const safeEscaped = cleaned.replace(/\\/g, '\\\\').replace(/'/g, "\\'");
  if (!safeEscaped) {
    return "trashed = false and (name contains 'dod_master' or name contains '.db' or name contains '.sqlite' or name contains '.zip')";
  }
  return `trashed = false and name contains '${safeEscaped}'`;
}

export function classifyDriveFileKind(name: string): 'sqlite' | 'wal' | 'shm' | 'archive' | 'other' {
  const low = name.trim().toLowerCase();
  if (low.endsWith('.db-wal')) {
    return 'wal';
  }
  if (low.endsWith('.db-shm')) {
    return 'shm';
  }
  if (low.endsWith('.zip')) {
    return 'archive';
  }
  if (low.endsWith('.db') || low.endsWith('.sqlite') || low.endsWith('.sqlite3')) {
    return 'sqlite';
  }
  return 'other';
}

export interface ValidatedDriveImportPayload {
  fileId: string;
  fileName: string;
  walFileId: string | null;
  shmFileId: string | null;
  overwriteConfirmed: boolean;
}

export function validateDriveImportPayload(
  rawBody: unknown
): { ok: true; payload: ValidatedDriveImportPayload } | { ok: false; error: string } {
  if (!rawBody || typeof rawBody !== 'object') {
    return { ok: false, error: 'Request body must be a JSON object.' };
  }
  const body = rawBody as Record<string, unknown>;
  const fileId = typeof body.fileId === 'string' ? body.fileId.trim() : '';
  if (!DRIVE_FILE_ID_RE.test(fileId)) {
    return { ok: false, error: 'Invalid Google Drive fileId.' };
  }

  const rawFileName = typeof body.fileName === 'string' ? path.basename(body.fileName.trim()) : 'dod_master.db';
  const fileName = rawFileName || 'dod_master.db';
  const kind = classifyDriveFileKind(fileName);
  if (kind !== 'sqlite' && kind !== 'archive') {
    return {
      ok: false,
      error: 'Selected Google Drive file must be a .db, .sqlite, .sqlite3, or .zip archive.',
    };
  }

  let walFileId: string | null = null;
  if (body.walFileId !== undefined && body.walFileId !== null && body.walFileId !== '') {
    if (typeof body.walFileId !== 'string' || !DRIVE_FILE_ID_RE.test(body.walFileId.trim())) {
      return { ok: false, error: 'Invalid companion WAL fileId.' };
    }
    walFileId = body.walFileId.trim();
  }

  let shmFileId: string | null = null;
  if (body.shmFileId !== undefined && body.shmFileId !== null && body.shmFileId !== '') {
    if (typeof body.shmFileId !== 'string' || !DRIVE_FILE_ID_RE.test(body.shmFileId.trim())) {
      return { ok: false, error: 'Invalid companion SHM fileId.' };
    }
    shmFileId = body.shmFileId.trim();
  }

  const overwriteConfirmed = body.overwriteConfirmed === true;

  return {
    ok: true,
    payload: {
      fileId,
      fileName,
      walFileId,
      shmFileId,
      overwriteConfirmed,
    },
  };
}

export function resolveSafeTargetDbPath(
  rootDir: string,
  dbPathOverride?: string,
  env: NodeJS.ProcessEnv = process.env
): string {
  const resolvedRoot = path.resolve(rootDir);
  if (dbPathOverride && dbPathOverride.trim()) {
    const candidate = path.resolve(resolvedRoot, dbPathOverride.trim());
    if (!candidate.startsWith(resolvedRoot + path.sep)) {
      throw new Error('Target DB path escapes workspace root.');
    }
    return candidate;
  }
  const fileVals = parseEnvFileValues(path.join(resolvedRoot, '.env'));
  const rawEnvDb = String(env.DOD_DB_PATH ?? fileVals.DOD_DB_PATH ?? '').trim();
  if (rawEnvDb) {
    if (process.platform !== 'win32' && /^(?:[A-Za-z]:[\\/]|\\\\)/.test(rawEnvDb)) {
      const winLeaf = path.win32.basename(rawEnvDb).trim();
      const winExt = path.extname(winLeaf).toLowerCase();
      if (winLeaf && (winExt === '.db' || winExt === '.sqlite' || winExt === '.sqlite3')) {
        return path.join(resolvedRoot, winLeaf);
      }
      return path.join(resolvedRoot, 'dod_master.db');
    }
    const candidate = path.resolve(resolvedRoot, rawEnvDb);
    if (!candidate.startsWith(resolvedRoot + path.sep) && candidate !== resolvedRoot) {
      throw new Error('Configured DOD_DB_PATH escapes workspace root.');
    }
    if (candidate === resolvedRoot || (fs.existsSync(candidate) && fs.statSync(candidate).isDirectory())) {
      return path.join(candidate, 'dod_master.db');
    }
    return candidate;
  }
  return path.join(resolvedRoot, 'dod_master.db');
}

export function buildDriveFileUrl(fileId: string, queryParams: Record<string, string>): string {
  if (!DRIVE_FILE_ID_RE.test(fileId)) {
    throw new Error('Invalid Google Drive fileId.');
  }
  const url = new URL(`https://www.googleapis.com/drive/v3/files/${encodeURIComponent(fileId)}`);
  for (const [k, v] of Object.entries(queryParams)) {
    url.searchParams.set(k, v);
  }
  return url.toString();
}


