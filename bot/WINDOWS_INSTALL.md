# Dawn of Demise Bot — Windows Install Guide (Mudlet 5.0.2 + Python 3.10+)

## 1. Prerequisites
1. **Python 3.10 or newer** for Windows (from python.org). During setup, check **"Add Python to PATH"**.
   - Verify in PowerShell or Command Prompt:
     ```powershell
     python --version
     ```
   - No third-party pip packages are required! The Python brain uses only the Python standard library (`asyncio`, `sqlite3`, `json`, `re`, `logging`, `unittest`).
2. **Mudlet 5.0.2** for Windows connected to your Dawn of Demise profile.

---

## 2. Install the Python Brain
1. Create a folder on Windows, e.g. `C:\DoD_Bot\`.
2. Place the Python files inside `C:\DoD_Bot\python\`:
   - `config.py`
   - `db.py`
   - `parser.py`
   - `crawler.py`
   - `mapper.py`
   - `brain.py`
   - `tests\test_parser.py`
   - `tests\test_crawler.py`
   - `tests\test_mapper.py`
3. Run the automated unit test suite before connecting to the live MUD:
   ```powershell
   cd C:\DoD_Bot\python
   python -m unittest discover -s tests -v
   ```
   All tests must pass with zero errors.
4. Start the Python brain server:
   ```powershell
   python brain.py
   ```
   You should see:
   `DoD Python Brain listening on ('127.0.0.1', 4765) (DB: dod_master.db)`

---

## 3. Install the Mudlet 5.0.2 Lua Bridge
1. Open Mudlet 5.0.2 and load your Dawn of Demise profile.
2. Open **Scripts** (`Alt+I` or toolbar `Scripts`).
3. Click **Add Group** and name it `DoD_Bot_Bridge`.
4. Click **Add Item** inside `DoD_Bot_Bridge` and name it `bridge_core`.
5. Paste the entire contents of `dod_bot_bridge.lua` into the script editor and click **Save Item**.
6. Verify **LuaSocket** is available in Mudlet:
   - In Mudlet's command bar, run:
     `lua local ok, s = pcall(require, "socket"); cecho(tostring(ok) .. "\n")`
   - If `true`, LuaSocket is ready.
   - If `false`, copy `socket/core.dll` and `socket.lua` (matching Mudlet 5.0.2's Lua 5.1 64-bit ABI) into Mudlet's `mudlet-lua\lua\` folder or install Lua 5.1 LuaSocket and add its path to `package.cpath` / `package.path`.

---

## 4. Connect & Verify Safely
1. Make sure `python brain.py` is running in PowerShell.
2. In Mudlet, type:
   `#botconnect`
   - Mudlet will print: `[DoD-Bot] Connected to Python brain at 127.0.0.1:4765`
   - Python will log: `Mudlet handshake: client=Mudlet 5.0.2 enabled=False kill_switch=False`
3. Note that **bot sending starts DISABLED** for safety.
4. Test the kill switch first:
   - Type `#botstatus` to inspect counters.
   - Type `#botstart` to enable autonomous crawling.
   - Immediately type `#botstop` at any time to halt all command queues and abort active captures.

---

## 5. Resuming & Multi-Class Coverage
- All state is saved in `C:\DoD_Bot\python\dod_master.db`.
- If you stop mid-crawl with `#botstop` or close Mudlet, restarting `python brain.py` and typing `#botconnect` + `#botstart` resumes from the first missing help topic or pending crawl step without creating duplicates.
- If `slist <class>` is refused for classes other than your current character, log in with a character of that class and type `#botstart` — the crawler automatically retries refused classes and fills higher-level `hlist` topics if a higher-level character logs in.
