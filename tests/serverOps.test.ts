import assert from 'node:assert/strict';
import fs from 'node:fs';
import http from 'node:http';
import os from 'node:os';
import path from 'node:path';
import test from 'node:test';
import type { AddressInfo } from 'node:net';
import { spawnSync } from 'node:child_process';
import {
  buildDriveFileUrl,
  buildDriveSearchQuery,
  buildLocalBrainUrl,
  extractBearerToken,
  normalizeOperationalState,
  resolveBridgeSettings,
  resolveSafeTargetDbPath,
  syncAndValidateUnbundledAssets,
  validateControlPayload,
  validateDriveImportPayload,
} from '../serverOps';
import { createWorkbenchApp } from '../server';

function startTestServer(rootDir: string, portOverride: number, dbPathOverride: string): Promise<{
  baseUrl: string;
  close: () => Promise<void>;
}> {
  const app = createWorkbenchApp({ rootDir, portOverride, dbPathOverride });
  const server = http.createServer(app);
  return new Promise((resolve) => {
    server.listen(0, '127.0.0.1', () => {
      const addr = server.address() as AddressInfo;
      resolve({
        baseUrl: `http://127.0.0.1:${addr.port}`,
        close: () => new Promise<void>((resClose) => server.close(() => resClose())),
      });
    });
  });
}

test('serverOps pure validators and state classifier enforce allowlists and localhost pinning', () => {
  assert.equal(buildLocalBrainUrl(4765, '/bridge/control'), 'http://127.0.0.1:4765/bridge/control');
  assert.throws(() => buildLocalBrainUrl(0, '/bridge/control'));
  assert.throws(() => buildLocalBrainUrl(4765, '/etc/passwd'));

  const validStop = validateControlPayload({ action: 'botstop', reason: 'test' });
  assert.equal(validStop.ok, true);

  const invalidAction = validateControlPayload({ action: 'exec_shell' });
  assert.equal(invalidAction.ok, false);

  const validMode = validateControlPayload({ action: 'set_mode', mode: 'autonomous_verification' });
  assert.equal(validMode.ok, true);

  const invalidMode = validateControlPayload({ action: 'set_mode', mode: 'unsafe_mode' });
  assert.equal(invalidMode.ok, false);

  for (const stateId of [
    'brain_offline_or_failed',
    'db_unavailable',
    'bridge_disconnected',
    'game_disconnected',
    'bot_stopped',
    'verifying',
    'paused_stuck',
    'running',
  ]) {
    assert.equal(normalizeOperationalState(stateId).id, stateId);
  }
  assert.equal(normalizeOperationalState('unknown_xyz').id, 'brain_offline_or_failed');
});

test('resolveBridgeSettings reads .env without leaking outside server and treats DOD_BRIDGE_TOKEN as optional', () => {
  const emptyDir = fs.mkdtempSync(path.join(os.tmpdir(), 'dod-ops-noenv-'));
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'dod-ops-env-'));
  try {
    // 1. Omitted completely (no .env, no env var) -> localhost defaults, authConfigured=false
    const omittedCfg = resolveBridgeSettings(emptyDir, {});
    assert.equal(omittedCfg.host, '127.0.0.1');
    assert.equal(omittedCfg.port, 4765);
    assert.equal(omittedCfg.authConfigured, false);
    assert.equal(omittedCfg.bridgeToken, '');

    // 2. Empty string "" (matches .env.example) -> authConfigured=false
    fs.writeFileSync(path.join(emptyDir, '.env'), 'DOD_BRIDGE_TOKEN=""\n', 'utf8');
    const blankCfg = resolveBridgeSettings(emptyDir, {});
    assert.equal(blankCfg.authConfigured, false);
    assert.equal(blankCfg.bridgeToken, '');

    // 3. Deliberately configured token -> authConfigured=true and preserves token
    fs.writeFileSync(
      path.join(dir, '.env'),
      'DOD_BRIDGE_PORT=4911\nDOD_BRIDGE_TOKEN="secret_tok_abc"\n',
      'utf8'
    );
    const cfg = resolveBridgeSettings(dir, {});
    assert.equal(cfg.host, '127.0.0.1');
    assert.equal(cfg.port, 4911);
    assert.equal(cfg.authConfigured, true);
    assert.equal(cfg.bridgeToken, 'secret_tok_abc');
  } finally {
    fs.rmSync(emptyDir, { recursive: true, force: true });
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test('Express workbench API enforces CSRF, distinguishes missing DB, switches characters safely, and keeps secrets hidden', async () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'dod-ops-http-'));
  const repoRoot = process.cwd();
  const dbPath = path.join(dir, 'never_created.db');
  fs.writeFileSync(
    path.join(dir, 'dod_profiles.json'),
    JSON.stringify(
      {
        active_character: 'loriska',
        research_character: 'kaelindra',
        credentials_file: 'dod_local_credentials.json',
        trusted_players: [],
        profiles: {
          loriska: { name: 'Loriska', race: 'Human', class_name: 'Warrior' },
          kaelindra: { name: 'Kaelindra', race: 'Half-Elf', class_name: 'Ranger' },
          example_char: { name: 'ExampleChar' },
        },
      },
      null,
      2
    ),
    'utf8'
  );
  fs.writeFileSync(path.join(dir, '.gitignore'), 'dod_local_credentials.json\n.env\n', 'utf8');
  fs.symlinkSync(path.join(repoRoot, 'dod_bot_pkg'), path.join(dir, 'dod_bot_pkg'));

  const srv = await startTestServer(dir, 49991, dbPath);
  try {
    // 1. GET /api/status is non-mutating and reports db_unavailable when DB absent
    const stRes = await fetch(`${srv.baseUrl}/api/status`);
    assert.equal(stRes.status, 200);
    const stBody = (await stRes.json()) as {
      operational_state?: { id?: string };
      database?: { exists?: boolean };
    };
    assert.equal(stBody.operational_state?.id, 'db_unavailable');
    assert.equal(stBody.database?.exists, false);
    assert.equal(fs.existsSync(dbPath), false);

    // 2. Mutating POST without X-Requested-With returns 403
    const csrfRes = await fetch(`${srv.baseUrl}/api/ops/brain/stop`, { method: 'POST' });
    assert.equal(csrfRes.status, 403);

    // 3. Control when Brain offline returns 503 brain_offline_or_failed
    const ctrlOffline = await fetch(`${srv.baseUrl}/api/ops/control`, {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        'X-Requested-With': 'DoD-Workbench',
      },
      body: JSON.stringify({ action: 'botstop' }),
    });
    assert.equal(ctrlOffline.status, 503);
    const ctrlOfflineBody = (await ctrlOffline.json()) as { error?: string };
    assert.equal(ctrlOfflineBody.error, 'brain_offline_or_failed');

    // 4. Character switching validates profile IDs and mutates active_character cleanly
    const badSwitch = await fetch(`${srv.baseUrl}/api/ops/character/select`, {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        'X-Requested-With': 'DoD-Workbench',
      },
      body: JSON.stringify({ characterId: 'example_char' }),
    });
    assert.equal(badSwitch.status, 400);

    const okSwitch = await fetch(`${srv.baseUrl}/api/ops/character/select`, {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        'X-Requested-With': 'DoD-Workbench',
      },
      body: JSON.stringify({ characterId: 'kaelindra' }),
    });
    assert.equal(okSwitch.status, 200);
    const profilesAfter = JSON.parse(
      fs.readFileSync(path.join(dir, 'dod_profiles.json'), 'utf8')
    ) as { active_character?: string };
    assert.equal(profilesAfter.active_character, 'kaelindra');
    assert.equal(fs.existsSync(dbPath), false);

    // 5. Non-mutating diagnostics endpoint runs cleanly without creating DB
    const diagRes = await fetch(`${srv.baseUrl}/api/ops/diagnostics`, {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        'X-Requested-With': 'DoD-Workbench',
      },
      body: JSON.stringify({}),
    });
    assert.equal(diagRes.status, 200);
    assert.equal(fs.existsSync(dbPath), false);
  } finally {
    await srv.close();
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test('syncAndValidateUnbundledAssets warns on absent src/assets, throws on missing referenced assets, and verifies copied assets (#31, #32)', () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'dod-assets-'));
  try {
    const distDir = path.join(dir, 'dist');
    fs.mkdirSync(distDir, { recursive: true });
    fs.writeFileSync(path.join(distDir, 'index.html'), '<html><body><p>No assets</p></body></html>', 'utf8');

    // 1. Missing src/assets with zero references warns explicitly instead of silent skip
    const warnings: string[] = [];
    const noSrcRes = syncAndValidateUnbundledAssets(dir, distDir, { warn: (m) => warnings.push(m) });
    assert.equal(noSrcRes.srcAssetsExists, false);
    assert.equal(noSrcRes.copiedCount, 0);
    assert.equal(warnings.length, 1);
    assert.match(warnings[0], /skipping copy/i);

    // 2. Built HTML/JS referencing /src/assets/images/banner.png fails when missing
    fs.writeFileSync(
      path.join(distDir, 'index.html'),
      '<html><body><img src="/src/assets/images/banner.png" /></body></html>',
      'utf8'
    );
    assert.throws(
      () => syncAndValidateUnbundledAssets(dir, distDir, { warn: () => {} }),
      /Missing referenced production assets/
    );

    // 3. Providing src/assets/images/banner.png copies & validates cleanly
    fs.mkdirSync(path.join(dir, 'src', 'assets', 'images'), { recursive: true });
    fs.writeFileSync(path.join(dir, 'src', 'assets', 'images', 'banner.png'), 'PNGDATA', 'utf8');
    const okRes = syncAndValidateUnbundledAssets(dir, distDir, { warn: () => {} });
    assert.equal(okRes.srcAssetsExists, true);
    assert.equal(okRes.copiedCount, 1);
    assert.deepEqual(okRes.referencedAssets, ['images/banner.png']);
    assert.deepEqual(okRes.missingAssets, []);
    assert.equal(
      fs.readFileSync(path.join(distDir, 'src', 'assets', 'images', 'banner.png'), 'utf8'),
      'PNGDATA'
    );
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test('Drive validators enforce Bearer tokens, safe queries, fileId regex, and workspace confinement', () => {
  assert.equal(extractBearerToken(undefined), null);
  assert.equal(extractBearerToken('Basic abc'), null);
  assert.equal(extractBearerToken('Bearer short'), null);
  assert.equal(extractBearerToken('Bearer ya29.valid_token_1234567890'), 'ya29.valid_token_1234567890');

  assert.match(buildDriveSearchQuery(''), /dod_master/);
  assert.equal(
    buildDriveSearchQuery("dod'master\\test"),
    "trashed = false and name contains 'dod\\'master\\\\test'"
  );

  assert.equal(
    buildDriveFileUrl('1AbCdEfGhIjKlMnOp', { alt: 'media' }),
    'https://www.googleapis.com/drive/v3/files/1AbCdEfGhIjKlMnOp?alt=media'
  );
  assert.throws(() => buildDriveFileUrl('../bad', { alt: 'media' }));

  const valid = validateDriveImportPayload({
    fileId: '1AbCdEfGhIjKlMnOp',
    fileName: 'subdir/dod_master.db',
    overwriteConfirmed: false,
  });
  assert.equal(valid.ok, true);
  if (valid.ok) {
    assert.equal(valid.payload.fileName, 'dod_master.db');
  }

  const badExt = validateDriveImportPayload({
    fileId: '1AbCdEfGhIjKlMnOp',
    fileName: 'secret.txt',
  });
  assert.equal(badExt.ok, false);

  const tmpRoot = fs.mkdtempSync(path.join(os.tmpdir(), 'dod-path-confine-'));
  try {
    assert.equal(resolveSafeTargetDbPath(tmpRoot, undefined, {}), path.join(path.resolve(tmpRoot), 'dod_master.db'));
    if (process.platform !== 'win32') {
      assert.equal(
        resolveSafeTargetDbPath(tmpRoot, undefined, { DOD_DB_PATH: 'C:\\Users\\shotu\\Desktop\\DodBot' }),
        path.join(path.resolve(tmpRoot), 'dod_master.db')
      );
      assert.equal(
        resolveSafeTargetDbPath(tmpRoot, undefined, { DOD_DB_PATH: 'C:\\Users\\shotu\\Desktop\\DodBot\\custom.db' }),
        path.join(path.resolve(tmpRoot), 'custom.db')
      );
    }
    assert.throws(() => resolveSafeTargetDbPath(tmpRoot, '../outside.db'));
  } finally {
    fs.rmSync(tmpRoot, { recursive: true, force: true });
  }
});

test('Drive HTTP routes enforce Bearer auth, verify staged SQLite read-only, require overwrite confirm, and create backups', async () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'dod-drive-http-'));
  const repoRoot = process.cwd();
  const dbPath = path.join(dir, 'dod_master.db');
  fs.writeFileSync(
    path.join(dir, 'dod_profiles.json'),
    JSON.stringify({ active_character: 'loriska', profiles: { loriska: { name: 'Loriska' } } }),
    'utf8'
  );
  fs.symlinkSync(path.join(repoRoot, 'dod_bot_pkg'), path.join(dir, 'dod_bot_pkg'));

  // Build a real temporary Squishums DB outside target path as Drive download fixture
  const fixtureDbPath = path.join(dir, 'fixture_source.db');
  const pyBuild = spawnSync(
    'python3',
    [
      '-B',
      '-c',
      'import sys; from dod_bot_pkg.db import BotDatabase; db = BotDatabase(sys.argv[1]); db.conn.execute("UPDATE character_state SET char_name=?, level=? WHERE id=1", ("Loriska", 5)); db.conn.commit(); db.close()',
      fixtureDbPath,
    ],
    { cwd: repoRoot, encoding: 'utf8' }
  );
  assert.equal(pyBuild.status, 0, pyBuild.stderr);
  const validDbBytes = fs.readFileSync(fixtureDbPath);
  fs.unlinkSync(fixtureDbPath);

  const originalFetch = globalThis.fetch;
  let serveCorruptBytes = false;
  globalThis.fetch = (async (input: string | URL | Request, init?: RequestInit): Promise<Response> => {
    const urlStr = typeof input === 'string' ? input : input instanceof URL ? input.toString() : input.url;
    if (urlStr.startsWith('https://www.googleapis.com/drive/v3/files')) {
      if (urlStr.includes('alt=media')) {
        const bodyBytes = serveCorruptBytes ? Buffer.from('not-sqlite-data') : validDbBytes;
        return new Response(bodyBytes, { status: 200 });
      }
      if (urlStr.includes('/1ValidDriveFileId99')) {
        return new Response(
          JSON.stringify({ id: '1ValidDriveFileId99', name: 'dod_master.db', size: String(validDbBytes.length) }),
          { status: 200, headers: { 'Content-Type': 'application/json' } }
        );
      }
      return new Response(
        JSON.stringify({
          files: [
            {
              id: '1ValidDriveFileId99',
              name: 'dod_master.db',
              mimeType: 'application/octet-stream',
              size: String(validDbBytes.length),
              modifiedTime: '2026-12-28T00:00:00Z',
              parents: ['folder_1'],
            },
          ],
        }),
        { status: 200, headers: { 'Content-Type': 'application/json' } }
      );
    }
    return originalFetch(input, init);
  }) as typeof fetch;

  const srv = await startTestServer(dir, 49992, dbPath);
  try {
    // 1. Missing Bearer token fails cleanly
    const unauthList = await originalFetch(`${srv.baseUrl}/api/drive/files`);
    assert.equal(unauthList.status, 401);

    // 2. Listing returns Drive candidate cleanly
    const authList = await originalFetch(`${srv.baseUrl}/api/drive/files?q=dod_master`, {
      headers: { Authorization: 'Bearer ya29.test_drive_token_12345' },
    });
    assert.equal(authList.status, 200);
    const listJson = (await authList.json()) as { ok?: boolean; files?: Array<{ id: string }>; targetDbExists?: boolean };
    assert.equal(listJson.ok, true);
    assert.equal(listJson.files?.[0]?.id, '1ValidDriveFileId99');
    assert.equal(listJson.targetDbExists, false);

    // 3. Invalid bytes rejected at staging verification (422) without creating target DB
    serveCorruptBytes = true;
    const corruptRes = await originalFetch(`${srv.baseUrl}/api/drive/import`, {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        'X-Requested-With': 'DoD-Workbench',
        Authorization: 'Bearer ya29.test_drive_token_12345',
      },
      body: JSON.stringify({
        fileId: '1ValidDriveFileId99',
        fileName: 'dod_master.db',
        overwriteConfirmed: false,
      }),
    });
    assert.equal(corruptRes.status, 422);
    assert.equal(fs.existsSync(dbPath), false);

    // 4. Valid SQLite DB passes verification and copies cleanly to dod_master.db
    serveCorruptBytes = false;
    const okRes = await originalFetch(`${srv.baseUrl}/api/drive/import`, {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        'X-Requested-With': 'DoD-Workbench',
        Authorization: 'Bearer ya29.test_drive_token_12345',
      },
      body: JSON.stringify({
        fileId: '1ValidDriveFileId99',
        fileName: 'dod_master.db',
        overwriteConfirmed: false,
      }),
    });
    assert.equal(okRes.status, 200);
    const okBody = (await okRes.json()) as {
      ok?: boolean;
      sha256?: string;
      verification?: { integrity_check?: string };
    };
    assert.equal(okBody.ok, true);
    assert.equal(okBody.verification?.integrity_check, 'ok');
    assert.equal(fs.existsSync(dbPath), true);

    // 5. Re-importing without overwriteConfirmed=true returns 409; with true creates backup first
    const gateRes = await originalFetch(`${srv.baseUrl}/api/drive/import`, {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        'X-Requested-With': 'DoD-Workbench',
        Authorization: 'Bearer ya29.test_drive_token_12345',
      },
      body: JSON.stringify({
        fileId: '1ValidDriveFileId99',
        fileName: 'dod_master.db',
        overwriteConfirmed: false,
      }),
    });
    assert.equal(gateRes.status, 409);

    const overwriteRes = await originalFetch(`${srv.baseUrl}/api/drive/import`, {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        'X-Requested-With': 'DoD-Workbench',
        Authorization: 'Bearer ya29.test_drive_token_12345',
      },
      body: JSON.stringify({
        fileId: '1ValidDriveFileId99',
        fileName: 'dod_master.db',
        overwriteConfirmed: true,
      }),
    });
    assert.equal(overwriteRes.status, 200);
    const overwriteBody = (await overwriteRes.json()) as { backupPath?: string | null };
    assert.ok(overwriteBody.backupPath && fs.existsSync(overwriteBody.backupPath));

    // 6. A failed post-copy verification must not report success or leave the new DB installed.
    const priorDbPath = path.join(dir, 'prior.db');
    const priorBuild = spawnSync(
      'python3',
      [
        '-B',
        '-c',
        'import sys; from dod_bot_pkg.db import BotDatabase; db = BotDatabase(sys.argv[1]); db.conn.execute("UPDATE character_state SET char_name=?, level=? WHERE id=1", ("Previous", 77)); db.conn.commit(); db.close()',
        priorDbPath,
      ],
      { cwd: repoRoot, encoding: 'utf8' }
    );
    assert.equal(priorBuild.status, 0, priorBuild.stderr);
    const priorBytes = fs.readFileSync(priorDbPath);
    fs.copyFileSync(priorDbPath, dbPath);

    const pythonLookup = spawnSync('which', ['python3'], { encoding: 'utf8' });
    const realPython = pythonLookup.stdout.trim();
    assert.equal(pythonLookup.status, 0, pythonLookup.stderr);
    assert.ok(realPython);
    const fakeBin = path.join(dir, 'fake-python-bin');
    fs.mkdirSync(fakeBin, { recursive: true });
    const verifyCountPath = path.join(dir, 'verify-count');
    const fakePythonPath = path.join(fakeBin, 'python3');
    fs.writeFileSync(
      fakePythonPath,
      [
        '#!/bin/sh',
        'case "$*" in',
        '  *"--verify-staged"*)',
        '    count=0',
        `    if [ -f "${verifyCountPath}" ]; then count=$(cat "${verifyCountPath}"); fi`,
        '    count=$((count + 1))',
        `    printf '%s' "$count" > "${verifyCountPath}"`,
        '    if [ "$count" -ge 2 ]; then',
        `      echo '{"ok":false,"error":"injected final verification failure"}'`,
        '      exit 1',
        '    fi',
        '    ;;',
        'esac',
        `exec "${realPython}" "$@"`,
        '',
      ].join('\n'),
      { mode: 0o755 }
    );

    const originalPath = process.env.PATH;
    process.env.PATH = `${fakeBin}${path.delimiter}${originalPath ?? ''}`;
    let failedFinalVerifyRes: Response;
    try {
      failedFinalVerifyRes = await originalFetch(`${srv.baseUrl}/api/drive/import`, {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
          'X-Requested-With': 'DoD-Workbench',
          Authorization: 'Bearer ya29.test_drive_token_12345',
        },
        body: JSON.stringify({
          fileId: '1ValidDriveFileId99',
          fileName: 'dod_master.db',
          overwriteConfirmed: true,
        }),
      });
    } finally {
      if (originalPath === undefined) {
        delete process.env.PATH;
      } else {
        process.env.PATH = originalPath;
      }
    }
    assert.equal(failedFinalVerifyRes.status, 422);
    const failedFinalVerifyBody = (await failedFinalVerifyRes.json()) as {
      ok?: boolean;
      error?: string;
      backupPath?: string | null;
    };
    assert.equal(failedFinalVerifyBody.ok, false);
    assert.match(failedFinalVerifyBody.error ?? '', /previous database.*restored/i);
    assert.ok(failedFinalVerifyBody.backupPath && fs.existsSync(failedFinalVerifyBody.backupPath));
    assert.deepEqual(fs.readFileSync(dbPath), priorBytes);
  } finally {
    globalThis.fetch = originalFetch;
    await srv.close();
    fs.rmSync(dir, { recursive: true, force: true });
  }
});


