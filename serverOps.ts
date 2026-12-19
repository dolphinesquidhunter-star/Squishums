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
