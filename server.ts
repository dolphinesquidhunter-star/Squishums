import { spawn } from 'node:child_process';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import express, { type NextFunction, type Request, type Response } from 'express';

const __filename = fileURLToPath(import.meta.url);
const __dirname = path.dirname(__filename);

const ROOT_DIR = __dirname;
const PROFILES_PATH = path.join(ROOT_DIR, 'dod_profiles.json');
const DB_PATH = path.join(ROOT_DIR, 'dod_master.db');
const PORT = Number(process.env.PORT || 3000);
const HOST = '0.0.0.0';
const PROFILE_ID_RE = /^[a-z0-9_]{1,40}$/;

interface CommandResult {
  code: number | null;
  stdout: string;
  stderr: string;
  timedOut: boolean;
}

function runPython(
  args: string[],
  options: { stdinText?: string; timeoutMs?: number } = {}
): Promise<CommandResult> {
  const timeoutMs = options.timeoutMs ?? 25_000;
  return new Promise((resolve, reject) => {
    const child = spawn('python3', args, {
      cwd: ROOT_DIR,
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

function loadAllowedProfiles(): {
  activeCharacter: string | null;
  researchCharacter: string | null;
  allowedIds: Set<string>;
} {
  const allowedIds = new Set<string>();
  let activeCharacter: string | null = null;
  let researchCharacter: string | null = null;
  if (!fs.existsSync(PROFILES_PATH)) {
    return { activeCharacter, researchCharacter, allowedIds };
  }
  try {
    const raw = fs.readFileSync(PROFILES_PATH, 'utf8');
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

function resolveValidatedProfileId(rawId: unknown): string | null {
  if (typeof rawId !== 'string') {
    return null;
  }
  const trimmed = rawId.trim();
  const { activeCharacter, researchCharacter, allowedIds } = loadAllowedProfiles();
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

const DB_SUMMARY_SCRIPT = `
import json, os, sqlite3
db_path = "dod_master.db"
if not os.path.exists(db_path):
    print(json.dumps({"exists": False}))
    raise SystemExit(0)
conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
conn.row_factory = sqlite3.Row
def count(tbl):
    try:
        r = conn.execute(f"SELECT COUNT(*) FROM {tbl}").fetchone()
        return int(r[0]) if r else 0
    except Exception:
        return 0
state = None
try:
    row = conn.execute(
        "SELECT char_name, level, class_name, race, room_vnum, room_title, room_area, hp_cur, hp_max, mv_cur, mv_max, total_copper, updated_at FROM character_state WHERE id = 1"
    ).fetchone()
    if row:
        state = dict(row)
except Exception:
    pass
chars = []
try:
    rows = conn.execute(
        "SELECT char_name, race, class_name, level, total_xp_gained, cycles_completed, total_kills, current_area, current_room_vnum, status, updated_at FROM research_characters ORDER BY updated_at DESC LIMIT 10"
    ).fetchall()
    chars = [dict(r) for r in rows]
except Exception:
    pass
print(json.dumps({
    "exists": True,
    "counts": {
        "cartobot_areas": count("cartobot_areas"),
        "cartobot_rooms": count("cartobot_rooms"),
        "cartobot_exits": count("cartobot_exits"),
        "cartobot_mobs": count("cartobot_mobs"),
        "cartobot_items": count("cartobot_items"),
        "cartobot_discrepancies": count("cartobot_discrepancies"),
        "knowledge_claims": count("knowledge_claims"),
        "hlist_entries": count("help_entry_archive"),
        "research_experiments": count("research_experiments"),
        "command_log": count("command_log"),
    },
    "character_state": state,
    "research_characters": chars,
}))
`;

function verifySameOriginHeader(req: Request, res: Response, next: NextFunction): void {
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
        res.status(403).json({ error: 'Cross-origin credential requests are forbidden.' });
        return;
      }
    } catch {
      res.status(403).json({ error: 'Invalid request origin.' });
      return;
    }
  }
  next();
}

async function startServer(): Promise<void> {
  const app = express();
  app.set('trust proxy', 1);
  app.use(express.json({ limit: '16kb' }));

  app.get('/api/status', async (_req: Request, res: Response) => {
    res.setHeader('Cache-Control', 'no-store');
    try {
      const [valRes, dbRes] = await Promise.all([
        runPython(['-m', 'dod_bot_pkg.dev_research', '--validate-credentials'], { timeoutMs: 20_000 }),
        fs.existsSync(DB_PATH)
          ? runPython(['-c', DB_SUMMARY_SCRIPT], { timeoutMs: 10_000 })
          : Promise.resolve({ code: 0, stdout: '{"exists":false}', stderr: '', timedOut: false }),
      ]);

      if (valRes.timedOut || valRes.code !== 0) {
        res.status(500).json({
          error: 'Failed to inspect startup credential state.',
        });
        return;
      }

      const validationPayload = JSON.parse(valRes.stdout) as Record<string, unknown>;
      let dbSummary: Record<string, unknown> = { exists: false };
      if (dbRes.code === 0 && dbRes.stdout.trim()) {
        try {
          dbSummary = JSON.parse(dbRes.stdout) as Record<string, unknown>;
        } catch {
          dbSummary = { exists: fs.existsSync(DB_PATH) };
        }
      }

      res.json({
        ...validationPayload,
        database: dbSummary,
        checkedAt: new Date().toISOString(),
      });
    } catch {
      res.status(500).json({ error: 'Internal status inspection error.' });
    }
  });

  app.post('/api/credentials/recover', verifySameOriginHeader, async (req: Request, res: Response) => {
    res.setHeader('Cache-Control', 'no-store');
    const body = (req.body ?? {}) as { characterId?: unknown; password?: unknown };
    const validatedId = resolveValidatedProfileId(body.characterId);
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
        [
          '-m',
          'dod_bot_pkg.dev_research',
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
        res.status(400).json({
          error: 'Credential storage failed validation.',
        });
        return;
      }

      const parsed = JSON.parse(cmdRes.stdout) as Record<string, unknown>;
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
    const validatedId = resolveValidatedProfileId(body.characterId);
    if (!validatedId) {
      res.status(400).json({ error: 'Unknown or invalid character profile ID.' });
      return;
    }

    try {
      const cmdRes = await runPython(
        ['-m', 'dod_bot_pkg.dev_research', '--character', validatedId, '--inspect-readonly'],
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
      const parsed = JSON.parse(cmdRes.stdout) as Record<string, unknown>;
      res.json(parsed);
    } catch {
      res.status(500).json({ error: 'Failed to run live read-only inspection.' });
    }
  });

  if (process.env.NODE_ENV !== 'production') {
    const { createServer: createViteServer } = await import('vite');
    const vite = await createViteServer({
      server: { middlewareMode: true },
      appType: 'spa',
    });
    app.use(vite.middlewares);
  } else {
    const distDir = path.resolve(ROOT_DIR, 'dist');
    app.use(express.static(distDir));
    app.get('*', (_req: Request, res: Response) => {
      res.sendFile(path.join(distDir, 'index.html'));
    });
  }

  app.listen(PORT, HOST, () => {
    console.log(`Dawn of Demise Workbench listening on http://${HOST}:${PORT}`);
  });
}

void startServer();
