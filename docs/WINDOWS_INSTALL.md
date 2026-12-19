# Dawn of Demise Bot — Windows Install & Operations Guide (Mudlet 5.0.2 + Python 3.10+)

## 1. Prerequisites
1. **Python 3.10+** for Windows (from python.org, with **"Add Python to PATH"** checked).
   - Zero third-party pip packages required — uses only Python 3.10+ stdlib (`asyncio`, `sqlite3`, `json`, `re`, `logging`, `unittest`).
2. **Mudlet 5.0.2** for Windows connected to Dawn of Demise (`tdod.org:4000`).

## 2. Configure Profiles, Environment & Local Credentials
1. Edit `dod_profiles.json` in the project root with your **non-secret** character metadata (`name`, `race`, `class_name`, `trusted_players`, `active_character`). Never put passwords in `dod_profiles.json`.
2. Copy `dod_local_credentials.example.json` to `dod_local_credentials.json` (already listed in `.gitignore`) and enter your local password(s), or use the Workbench UI (`Live Ops & Credentials`).
3. Optional `.env` (see `.env.example`):
   - `DOD_BRIDGE_PORT=4765` (localhost bridge port; strictly bound to `127.0.0.1`)
   - `DOD_BRIDGE_TOKEN=...` (optional shared auth token if exposing or authenticating local tools)
   - `DOD_DB_PATH=dod_master.db` (override SQLite database path cleanly across all tools)

## 3. Run Offline Unit & Replay/Simulation Tests
```powershell
python -m unittest discover -s tests -v
```
Run the isolated offline Telnet replay & simulation report (zero live MUD traffic):
```powershell
python -m dod_bot_pkg.verify_launcher --replay-sim-only
```

## 4. Standard Startup & Shutdown (Windows Launchers or CLI)
### One-Click Launchers
- **`Start_Bot.bat`**: Runs non-mutating preflight + DB `PRAGMA quick_check` + verified backup into `backups/`, starts or reuses `BotBrain` strictly on `127.0.0.1:4765`, records `dod_brain.pid.json`, and waits for Mudlet `#botconnect`.
- **`Stop_Bot.bat`**: Sends `#botstop` + clean shutdown over `/bridge/control` and terminates only a verified `dod_bot_pkg.brain` PID from `dod_brain.pid.json`.
- **`Start_Autonomous_Verification.bat`** / **`Stop_Verification.bat`**: Runs or stops the scoped `#botverify` verification coordinator and writes sanitized reports to `reports/`.
- **`Stage0_Verify.bat`**: Runs Stage-0 offline unit/contract checks without mutating `dod_master.db`.

### Direct Python CLI Equivalents
```powershell
# Non-mutating diagnostics & status (never creates a blank dod_master.db)
python -m dod_bot_pkg.verify_launcher --brain-status
python -m dod_bot_pkg.verify_launcher --diagnostics

# Start / stop BotBrain safely
python -m dod_bot_pkg.verify_launcher --start-brain --require-existing-db
python -m dod_bot_pkg.verify_launcher --stop-brain
```

The Python server listens strictly on `127.0.0.1:4765` and exposes **both**:
- **Mudlet Built-in HTTP Local Bridge** (`/bridge/health`, `/bridge/connect`, `/bridge/push`, `/bridge/poll`, `/bridge/disconnect`, `/bridge/status`, `/bridge/control`)
- **LuaSocket TCP JSON-lines** (optional, if a compatible Lua 5.1 `socket` module is installed)

Optional PowerShell check that Python Brain is listening:
```powershell
Invoke-RestMethod http://127.0.0.1:4765/bridge/health
```
Expected JSON contains `"ok": true` and `"service": "dod_brain"`.

## 5. Install & Operate the Mudlet 5.0.2 Lua Bridge
1. Open Mudlet 5.0.2 -> **Scripts** (`Alt+I`).
2. Add Group `DoD_Bot_Bridge`, add Script Item `bridge_core`, and paste `mudlet/dod_bot_bridge.lua`.
3. Click **Save Item**.
   You should see:
   `[DoD-Bot] Bridge handlers & Geyser panel installed. Commands: #botconnect, #botdisconnect, #botcheck, #botdiag, #botstart, #botstop, #botrestoreprompt, #botstatus`
4. Connect to the Python brain:
   - Type `#botconnect` in Mudlet's command bar.
   - Stock Mudlet 5.0.2 on Windows automatically uses Mudlet's built-in HTTP fallback (`http://127.0.0.1:4765`) if LuaSocket is absent.
5. Confirm round-trip communication:
   - Type `#botcheck` (or run `lua dodBot.checkConnection()`) and confirm `BRIDGE: connected:http` (or `connected:luasocket`) in the Geyser status panel.
   - Type `#botdiag` (or run `lua dodBot.printDiagnostics()`) to inspect LuaSocket `package.path` / `package.cpath` search paths.
6. Mudlet Control Aliases:
   - `#botconnect` — connect Mudlet bridge to `127.0.0.1:4765`
   - `#botdisconnect` — cleanly disconnect Mudlet bridge and halt queues
   - `#botstart` — enable autonomous bot sending (`CommandGate`)
   - `#botstop` — instant emergency kill switch (halts sending immediately and clears queues)
   - `#botrestoreprompt` — restore original `prompt` and `fprompt`
   - `#botstatus` — print current bot/bridge state
   - `#botdiag` — print LuaSocket `package.path` / `package.cpath` search diagnostics

## 6. Database Safety & Recovery
- Non-mutating checks (`--validate-credentials`, `--brain-status`, `--diagnostics`, `/api/status`) open existing databases strictly read-only (`?mode=ro` + `PRAGMA query_only = ON`) and never create blank `dod_master.db` files.
- Before starting BotBrain or autonomous verification, `verify_launcher` creates an integrity-verified SQLite backup (`backups/dod_master_pre_verify_<timestamp>.db` + `PRAGMA quick_check`).
- If `dod_master.db` fails `PRAGMA quick_check`, startup refuses to overwrite or run against the damaged file (`db_unavailable`); restore from the newest verified file in `backups/`.

## 7. Why `require("socket")` Fails in Stock Mudlet 5.0.2 on Windows (Optional LuaSocket)
Stock Mudlet 5.0.2 on Windows embeds **Lua 5.1** and does **not** bundle `luasocket` (`socket.lua` and `socket/core.dll`). You do **not** need LuaSocket because `#botconnect` automatically uses Mudlet's built-in HTTP bridge fallback (`postHTTP` / `getHTTP`).

If you still want LuaSocket TCP mode:
1. Obtain a **Lua 5.1** Windows build of LuaSocket matching Mudlet's bitness (`socket.lua` and `socket/core.dll` — Lua 5.2/5.3/5.4 or mismatched bitness DLLs fail to load).
2. Extract into `<MudletHome>\luasocket\` (`<MudletHome>\luasocket\socket.lua` and `<MudletHome>\luasocket\socket\core.dll`, or set `lua dodBot.luaSocketDir = [[C:\path\to\luasocket]]` before `#botconnect`).
3. Run `#botdiag` (`lua dodBot.printDiagnostics()`) to confirm `LuaSocket: AVAILABLE (require('socket') succeeded).`.
