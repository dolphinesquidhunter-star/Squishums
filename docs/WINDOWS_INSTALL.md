# Dawn of Demise Bot — Windows Install Guide (Mudlet 5.0.2 + Python 3.10+)

## 1. Prerequisites
1. **Python 3.10+** for Windows (from python.org, with **"Add Python to PATH"** checked).
   - Zero third-party pip packages required — uses only Python 3.10+ stdlib (`asyncio`, `sqlite3`, `json`, `re`, `logging`, `unittest`).
2. **Mudlet 5.0.2** for Windows connected to Dawn of Demise.

## 2. Configure Profiles & Local Credentials
1. Edit `dod_profiles.json` in the project root with your **non-secret** character metadata (`name`, `race`, `class_name`, `trusted_players`, `active_character`). Never put passwords in `dod_profiles.json`.
2. Copy `dod_local_credentials.example.json` to `dod_local_credentials.json` (already listed in `.gitignore`) and enter your local password(s).

## 3. Run Offline Unit & Replay Tests
```powershell
python -m unittest discover -s tests -v
```

## 4. Start the Python Brain
```powershell
python -m dod_bot_pkg.brain
```
Expected log:
`DoD Python Brain listening on ('127.0.0.1', 4765) (DB: dod_master.db)`

The Python server listens on `127.0.0.1:4765` and automatically accepts **both**:
- **Mudlet Built-in HTTP Local Bridge** (`/bridge/health`, `/bridge/connect`, `/bridge/push`, `/bridge/poll`, `/bridge/disconnect`)
- **LuaSocket TCP JSON-lines** (if a compatible Lua 5.1 `socket` module is installed)

Optional PowerShell check that Python Brain is listening:
```powershell
Invoke-RestMethod http://127.0.0.1:4765/bridge/health
```
Expected JSON contains `"ok": true` and `"service": "dod_brain"`.

## 5. Install the Mudlet 5.0.2 Lua Bridge
1. Open Mudlet 5.0.2 -> **Scripts** (`Alt+I`).
2. Add Group `DoD_Bot_Bridge`, add Script Item `bridge_core`, and paste `mudlet/dod_bot_bridge.lua`.
3. Click **Save Item**.
   You should see:
   `[DoD-Bot] Bridge handlers & Geyser panel installed. Commands: #botconnect, #botcheck, #botdiag, #botstart, #botstop, #botrestoreprompt, #botstatus`
4. Connect to the Python brain:
   - Type `#botconnect` in Mudlet's command bar.
   - If LuaSocket is not installed (normal in stock Mudlet 5.0.2 on Windows), you will see:
     `[DoD-Bot] LuaSocket unavailable (...); switching to built-in Mudlet HTTP fallback.`
     `[DoD-Bot] Connected to Python brain at http://127.0.0.1:4765 (transport: Mudlet HTTP fallback)`
   - If a compatible Lua 5.1 LuaSocket is found, you will see:
     `[DoD-Bot] Connected to Python brain at 127.0.0.1:4765 (transport: LuaSocket TCP)`
5. Confirm the bridge is connected and round-tripping:
   - Type `#botcheck` (or run `lua dodBot.checkConnection()`).
   - Expected confirmation lines in Mudlet:
     - `[DoD-Bot] Bridge: connected=true | transport=http | http_fallback_ready=true | ...` (or `transport=luasocket`)
     - `[DoD-Bot] BRIDGE CHECK OK: Python brain answered ping/pong via ...`
     - `[DoD-Bot] BRIDGE CHECK OK: Python brain reachable at http://127.0.0.1:4765 ...`
   - Also verify the Geyser panel shows `BRIDGE: connected:http` (or `BRIDGE: connected:luasocket`).
6. Control commands:
   - `#botstart` — enable autonomous bot sending
   - `#botstop` — instant kill switch (halts all sending immediately)
   - `#botrestoreprompt` — restore original `prompt` and `fprompt`
   - `#botstatus` — print current bot/bridge state
   - `#botdiag` — print LuaSocket `package.path` / `package.cpath` search diagnostics

## 6. Why `require("socket")` Fails in Stock Mudlet 5.0.2 on Windows (and Optional LuaSocket Setup)
Stock Mudlet 5.0.2 on Windows embeds **Lua 5.1** and does **not** bundle `luasocket` (`socket.lua` and `socket/core.dll`), and its default `package.path` (`.\?.lua;!\lua\?.lua;...`) and `package.cpath` (`.\?.dll;!\?.dll;!\loadall.dll`) do not include profile subdirectories or LuaRocks 5.1 paths.

You do **not** need LuaSocket because `#botconnect` automatically uses Mudlet's built-in HTTP bridge fallback (`postHTTP` / `getHTTP`).

If you still want LuaSocket TCP mode:
1. Obtain a **Lua 5.1** Windows build of LuaSocket matching Mudlet's bitness (32-bit vs 64-bit — a Lua 5.2/5.3/5.4 DLL or wrong-architecture DLL will fail to load `socket/core.dll`).
2. Extract it into `<MudletHome>\luasocket\` (where `<MudletHome>` is returned by `lua cecho(getMudletHomeDir().."\n")`), either as:
   - `<MudletHome>\luasocket\socket.lua` and `<MudletHome>\luasocket\socket\core.dll`, **or**
   - `<MudletHome>\luasocket\lua\socket.lua` and `<MudletHome>\luasocket\clibs\socket\core.dll`.
   (Alternatively, set `lua dodBot.luaSocketDir = [[C:\path\to\luasocket]]` before running `#botconnect`.)
3. `dod_bot_bridge.lua` automatically scans `<MudletHome>`, `LUAROCKS_PREFIX`, `%APPDATA%\LuaRocks`, `%LOCALAPPDATA%\Mudlet`, `%USERPROFILE%\.config\mudlet\luasocket`, `%ProgramFiles%\Mudlet`, and `C:\LuaRocks`, prepending discovered paths to `package.path` and `package.cpath`.
4. Run `#botdiag` (or `lua dodBot.printDiagnostics()`) to verify `LuaSocket: AVAILABLE (require('socket') succeeded).` or see the exact missing file / DLL ABI reason.

