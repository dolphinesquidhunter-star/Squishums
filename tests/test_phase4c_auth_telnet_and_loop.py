"""Phase 4C tests: authentication/env config, placeholder guard, standalone Telnet test tool,
Mudlet-only operational bridge mutual exclusion, and full Level 3 Cleric Mudlet-bridge loop.
"""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any
from urllib import request

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from dod_bot_pkg.brain import BotBrain
from dod_bot_pkg.command_gate import CommandGate
from dod_bot_pkg.config import (
    ActiveCharacterSession,
    BotConfig,
    CharacterCredentials,
    CharacterProfile,
    is_placeholder_profile,
    load_active_character_session,
    resolve_bridge_config,
    resolve_mud_connection_config,
)
from dod_bot_pkg.db import BotDatabase
from dod_bot_pkg.login import LoginManager, LoginState
from dod_bot_pkg.telnet_client import DO, DONT, GA, IAC, OPT_ECHO, SB, SE, WILL, WONT, TelnetLineClient


class FakeClock:
    def __init__(self, t: float = 1000.0) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t

    def advance(self, sec: float) -> None:
        self.t += sec


class TestPhase4CAuthConfigAndGuard(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.clock = FakeClock()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_placeholder_detection_and_env_override_without_touching_profiles_file(self) -> None:
        profiles_path = Path(self.tmp.name) / "dod_profiles.json"
        creds_path = Path(self.tmp.name) / "dod_local_credentials.json"
        env_path = Path(self.tmp.name) / ".env"

        profiles_path.write_text(
            json.dumps(
                {
                    "active_character": "example_char",
                    "credentials_file": "dod_local_credentials.json",
                    "profiles": {
                        "example_char": {
                            "name": "ExampleChar",
                            "race": "Human",
                            "class_name": "Warrior",
                        }
                    },
                }
            ),
            encoding="utf-8",
        )

        # Without env/local creds, placeholder is explicitly flagged
        sess_placeholder = load_active_character_session(
            profiles_path, creds_path, env_path=env_path, env={}
        )
        self.assertIsNotNone(sess_placeholder)
        assert sess_placeholder is not None
        self.assertTrue(is_placeholder_profile(sess_placeholder.profile))

        # Local .env supplies real credentials & Telnet config cleanly
        env_path.write_text(
            "\n".join(
                [
                    'DOD_MUD_HOST="tdod.org"',
                    'DOD_MUD_PORT="4000"',
                    'DOD_CONNECTION_MODE="telnet"',
                    'DOD_BRIDGE_HOST="127.0.0.1"',
                    'DOD_BRIDGE_PORT="4888"',
                    'DOD_BRIDGE_TOKEN="MockBridgeToken_77"',
                    'DOD_CHAR_NAME="TestCleric"',
                    'DOD_CHAR_PASSWORD="MockEnvPassword_42"',
                    'DOD_CHAR_CLASS="Cleric"',
                ]
            ),
            encoding="utf-8",
        )
        sess_env = load_active_character_session(
            profiles_path, creds_path, env_path=env_path, env={}
        )
        self.assertIsNotNone(sess_env)
        assert sess_env is not None
        self.assertFalse(is_placeholder_profile(sess_env.profile))
        self.assertEqual(sess_env.profile.name, "TestCleric")
        self.assertEqual(sess_env.profile.class_name, "Cleric")
        self.assertIsNotNone(sess_env.credentials)
        assert sess_env.credentials is not None
        self.assertEqual(sess_env.credentials.get_password_for_login(), "MockEnvPassword_42")
        self.assertNotIn("MockEnvPassword_42", repr(sess_env.credentials))

        with self.assertLogs("dod_config", level="WARNING"):
            conn_cfg = resolve_mud_connection_config(
                BotConfig(profiles_path=str(profiles_path), env_file=str(env_path)),
                env={},
            )
        self.assertEqual(conn_cfg["mud_host"], "tdod.org")
        self.assertEqual(conn_cfg["mud_port"], 4000)
        self.assertEqual(conn_cfg["connection_mode"], "mudlet")

        bridge_cfg = resolve_bridge_config(
            BotConfig(profiles_path=str(profiles_path), env_file=str(env_path)),
            env={},
        )
        self.assertEqual(bridge_cfg["host"], "127.0.0.1")
        self.assertEqual(bridge_cfg["port"], 4888)
        self.assertEqual(bridge_cfg["bridge_token"], "MockBridgeToken_77")
        self.assertTrue(bridge_cfg["auth_required"])

    def test_login_manager_refuses_placeholder_examplechar_before_sending_anything(self) -> None:
        db = BotDatabase(str(Path(self.tmp.name) / "placeholder_guard.db"))
        try:
            sent: list[str] = []
            halts: list[str] = []

            async def transport(cmd: str) -> list[str]:
                sent.append(cmd)
                return []

            gate = CommandGate(db, transport, clock=self.clock)
            sess = ActiveCharacterSession(
                profile=CharacterProfile(profile_id="example_char", name="ExampleChar", class_name="Warrior"),
                credentials=CharacterCredentials("ExampleChar", "dummy"),
                trusted_players=frozenset(),
            )
            lm = LoginManager(
                db,
                gate,
                lambda: sess,
                on_halt_and_report=halts.append,
                initially_logged_in=False,
            )
            lm.prepare_for_login()
            res = asyncio.run(lm.process_line("Enter your character's name or type NEW: "))
            self.assertEqual(res["action"], "aborted_unknown_screen")
            self.assertEqual(lm.state, LoginState.ERROR_UNKNOWN_SCREEN)
            self.assertEqual(sent, [])
            self.assertEqual(len(halts), 1)
            ok_creds, why = lm.has_valid_live_credentials()
            self.assertFalse(ok_creds)
            self.assertEqual(why, "placeholder_profile")
        finally:
            db.close()


class TestPhase4CTelnetProtocolAndArbitration(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.clock = FakeClock()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_telnet_client_handles_iac_crlf_lfcr_and_non_newline_prompt_tail(self) -> None:
        async def run_case() -> tuple[list[tuple[str, str, bool]], bytes]:
            received_on_server = bytearray()
            server_done = asyncio.Event()

            async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
                # Emit IAC DO 24 (TTYPE), IAC WILL 1 (ECHO), SB..SE, banner with \n\r, then non-newline prompt
                writer.write(
                    bytes([IAC, 253, 24, IAC, WILL, OPT_ECHO, IAC, SB, 24, 1, IAC, SE])
                    + b"Welcome to Dawn of Demise!\n\r"
                    + b"Enter your character's name or type NEW: "
                )
                await writer.drain()
                # Read client IAC negotiation + name reply
                deadline = asyncio.get_running_loop().time() + 2.0
                while asyncio.get_running_loop().time() < deadline:
                    try:
                        chunk = await asyncio.wait_for(reader.read(256), timeout=0.3)
                    except asyncio.TimeoutError:
                        break
                    if not chunk:
                        break
                    received_on_server.extend(chunk)
                    if b"loriska\r\n" in received_on_server:
                        break
                writer.write(b"<35hp 110m 100mv (day) >" + bytes([IAC, GA]))
                await writer.drain()
                await asyncio.sleep(0.15)
                server_done.set()
                writer.close()
                await writer.wait_closed()

            server = await asyncio.start_server(handle, "127.0.0.1", 0)
            port = server.sockets[0].getsockname()[1]
            lines: list[tuple[str, str, bool]] = []
            client = TelnetLineClient(
                "127.0.0.1",
                port,
                on_line=lambda raw, plain, hint: lines.append((raw, plain, hint)),
                prompt_flush_delay_sec=0.05,
                fallback_flush_delay_sec=0.12,
            )
            async with server:
                await client.connect()
                await asyncio.sleep(0.18)
                await client.send_command("loriska")
                await asyncio.wait_for(server_done.wait(), timeout=2.0)
                await client.close()
            return lines, bytes(received_on_server)

        lines, server_rx = asyncio.run(run_case())
        plain_lines = [p for _, p, _ in lines]
        self.assertIn("Welcome to Dawn of Demise!", plain_lines)
        self.assertIn("Enter your character's name or type NEW: ", plain_lines)
        self.assertIn("<35hp 110m 100mv (day) >", plain_lines)
        # Prompt hint should be False for login prompt and True for game prompt via IAC GA
        name_hints = [h for _, p, h in lines if "Enter your character's name" in p]
        game_hints = [h for _, p, h in lines if "<35hp 110m 100mv (day) >" in p]
        self.assertEqual(name_hints, [False])
        self.assertEqual(game_hints, [True])
        # Verify conservative Telnet negotiation replies (WONT 24, DO ECHO) and outbound CRLF
        self.assertIn(bytes([IAC, WONT, 24]), server_rx)
        self.assertIn(bytes([IAC, DO, OPT_ECHO]), server_rx)
        self.assertIn(b"loriska\r\n", server_rx)

    def test_mudlet_only_operational_bridge_and_http_luasocket_mutual_exclusion(self) -> None:
        cfg = BotConfig(
            db_path=str(Path(self.tmp.name) / "excl.db"),
            profiles_path=str(Path(self.tmp.name) / "missing_profiles.json"),
            bridge_token="TokenExcl_123",
            non_combat_min_delay=0.0,
            non_combat_max_delay=0.0,
        )
        brain = BotBrain(cfg, clock=self.clock)
        self.assertFalse(hasattr(brain, "connect_telnet"))
        self.assertEqual(brain.get_diagnostics()["connection_mode"], "mudlet")
        self.assertTrue(brain.get_diagnostics()["auth_required"])
        self.assertEqual(brain.active_transport_mode(), "none")

        def http_req(port: int, method: str, path: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
            url = f"http://127.0.0.1:{port}{path}"
            data = json.dumps(body).encode("utf-8") if body is not None else None
            headers = {"X-Bridge-Token": "TokenExcl_123"}
            if body is not None:
                headers["Content-Type"] = "application/json"
            req = request.Request(url, data=data, headers=headers, method=method)
            with request.urlopen(req, timeout=3.0) as resp:
                return json.loads(resp.read().decode("utf-8"))

        async def run_case() -> None:
            server = await asyncio.start_server(brain.handle_client, "127.0.0.1", 0)
            port = server.sockets[0].getsockname()[1]
            try:
                # 1. Connect via HTTP Mudlet bridge -> single active transport = http
                conn1 = await asyncio.to_thread(
                    http_req,
                    port,
                    "POST",
                    "/bridge/connect",
                    {"type": "hello", "enabled": False, "kill_switch": False, "token": "TokenExcl_123"},
                )
                self.assertTrue(conn1["ok"])
                http_sid = conn1["session_id"]
                self.assertEqual(brain.active_transport_mode(), "http")

                # 2. Connect via LuaSocket TCP -> supersedes HTTP cleanly
                r_tcp, w_tcp = await asyncio.open_connection("127.0.0.1", port)
                try:
                    w_tcp.write(
                        (
                            json.dumps(
                                {
                                    "type": "hello",
                                    "token": "TokenExcl_123",
                                    "enabled": False,
                                    "kill_switch": False,
                                }
                            )
                            + "\n"
                        ).encode("utf-8")
                    )
                    await w_tcp.drain()
                    first_line = await asyncio.wait_for(r_tcp.readline(), timeout=1.5)
                    self.assertEqual(json.loads(first_line.decode("utf-8")).get("type"), "status")
                    self.assertEqual(brain.active_transport_mode(), "luasocket")

                    # Superseded HTTP poll must see stale_session=True, connected=False
                    stale_poll = await asyncio.to_thread(
                        http_req, port, "GET", f"/bridge/poll?session={http_sid}&wait=0.0"
                    )
                    self.assertTrue(stale_poll.get("stale_session"))
                    self.assertFalse(stale_poll.get("connected"))

                    # 3. Reconnecting via HTTP supersedes LuaSocket writer cleanly
                    conn2 = await asyncio.to_thread(
                        http_req,
                        port,
                        "POST",
                        "/bridge/connect",
                        {"type": "hello", "enabled": False, "kill_switch": False, "token": "TokenExcl_123"},
                    )
                    self.assertTrue(conn2["ok"])
                    self.assertEqual(brain.active_transport_mode(), "http")
                    eof_check = await asyncio.wait_for(r_tcp.readline(), timeout=1.5)
                    self.assertEqual(eof_check, b"")
                finally:
                    w_tcp.close()
                    try:
                        await w_tcp.wait_closed()
                    except Exception:
                        pass

                # 4. Clean HTTP disconnect trips kill_switch and returns transport to none
                disc = await asyncio.to_thread(
                    http_req,
                    port,
                    "POST",
                    "/bridge/disconnect",
                    {"session_id": conn2["session_id"]},
                )
                self.assertTrue(disc["ok"])
                self.assertTrue(brain.kill_switch_active)
                self.assertEqual(brain.active_transport_mode(), "none")
            finally:
                server.close()
                await server.wait_closed()
                await brain.shutdown()
                brain.db.close()

        asyncio.run(run_case())


class TestPhase4CEndToEndLevel3ClericLoop(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.clock = FakeClock()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_full_mudlet_bridge_cleric_level3_inspect_and_autonomous_steps(self) -> None:
        profiles_path = Path(self.tmp.name) / "dod_profiles.json"
        creds_path = Path(self.tmp.name) / "dod_local_credentials.json"
        secret_pw = "MockClericSecret_987"
        bridge_tok = "MockBridgeSecret_456"
        profiles_path.write_text(
            json.dumps(
                {
                    "active_character": "loriska",
                    "credentials_file": "dod_local_credentials.json",
                    "profiles": {"loriska": {"name": "Loriska"}},
                }
            ),
            encoding="utf-8",
        )
        creds_path.write_text(
            json.dumps({"characters": {"loriska": {"account_or_name": "Loriska", "password": secret_pw}}}),
            encoding="utf-8",
        )

        async def run_e2e() -> dict[str, Any]:
            state: dict[str, Any] = {
                "room": 1700,
                "hp": 30,
                "hp_max": 38,
                "mana": 105,
                "mana_max": 120,
                "mv": 100,
                "mv_max": 100,
                "xp": 1500,
                "rat_alive": True,
                "in_combat": False,
                "cmds": [],
            }

            def prompt_line() -> str:
                if state["in_combat"]:
                    return (
                        f"<{state['hp']}/{state['hp_max']}hp {state['mana']}/{state['mana_max']}m "
                        f"{state['mv']}mv {state['xp']}/3000 350 >[a rabid rat: looks pretty hurt]"
                    )
                return f"<{state['hp']}hp {state['mana']}m {state['mv']}mv (day) >"

            def look_lines(room_id: int) -> list[str]:
                if room_id == 1700:
                    return [
                        "Temple Entrance",
                        "Tall limestone pillars guard the temple courtyard.",
                        "Exits: north east",
                    ]
                if room_id == 1701:
                    out = [
                        "Temple Cellar",
                        "Damp flagstones lead deeper beneath the shrine.",
                        "Exits: south",
                    ]
                    if state["rat_alive"]:
                        out.append("A small cellar rat is standing here.")
                    return out
                return ["Side Courtyard", "A quiet garden.", "Exits: west"]

            cfg = BotConfig(
                db_path=str(Path(self.tmp.name) / "cleric_mudlet_e2e.db"),
                profiles_path=str(profiles_path),
                credentials_path=str(creds_path),
                bridge_token=bridge_tok,
                non_combat_min_delay=0.0,
                non_combat_max_delay=0.0,
                combat_delay=0.0,
            )
            brain = BotBrain(cfg, clock=self.clock)
            brain.db.update_character_vitals(prompt_verified=1)
            brain.db.set_kv("crawl_completed", True)
            brain.capture_idle_timeout = 1.5
            brain.capture_post_line_idle_timeout = 0.25

            server = await asyncio.start_server(brain.handle_client, "127.0.0.1", 0)
            bridge_port = server.sockets[0].getsockname()[1]

            async def send_mudlet_line(writer: asyncio.StreamWriter, text: str, is_prompt: bool = False) -> None:
                pkt = {
                    "type": "line",
                    "raw_ansi": text,
                    "plain": text,
                    "is_prompt": is_prompt,
                }
                writer.write((json.dumps(pkt) + "\n").encode("utf-8"))
                await writer.drain()

            async def handle_mud_command(writer: asyncio.StreamWriter, cmd: str) -> None:
                state["cmds"].append(cmd)
                low = cmd.strip().lower()
                reply_lines: list[str] = []
                if low == "score":
                    reply_lines = [
                        "Score for Loriska the Cleric, level 3",
                        "Name : Loriska   Class : Cleric   Race : Human",
                        "Level : 3       Alignment : Good (350)",
                        f"Hitpoints : {state['hp']} of {state['hp_max']}   Mana : {state['mana']} of {state['mana_max']}   Move : {state['mv']} of {state['mv_max']}",
                        "Practices : 4   Trains : 1",
                        f"Experience : {state['xp']}   Total Copper : 250   Glory : 0",
                    ]
                elif low in ("equipment", "eq"):
                    reply_lines = ["You are using:", "<wielded>            a wooden mace"]
                elif low in ("inventory", "inv", "i"):
                    reply_lines = ["You are carrying:", "     a waterskin", "     a dry ration"]
                elif low in ("look", "l"):
                    reply_lines = look_lines(state["room"])
                elif low == "where":
                    reply_lines = ["You are in area Temple of Knat (By Minex).", "Loriska               Temple Entrance"]
                elif low in ("north", "n") and state["room"] == 1700:
                    state["room"] = 1701
                    reply_lines = look_lines(1701)
                elif low in ("south", "s") and state["room"] == 1701:
                    state["room"] = 1700
                    reply_lines = look_lines(1700)
                elif low in ("east", "e") and state["room"] == 1700:
                    state["room"] = 1702
                    reply_lines = look_lines(1702)
                elif low in ("west", "w") and state["room"] == 1702:
                    state["room"] = 1700
                    reply_lines = look_lines(1700)
                elif low.startswith("consider "):
                    reply_lines = ["You look evenly matched."]
                elif low.startswith("slist cleric"):
                    reply_lines = ["Spell 1: cure light (75%)  Spell 1: armor (75%)  Weapon 1: mace (80%)"]
                elif low == "commands":
                    reply_lines = ["[Info]", "score look north south east west consider kill cast"]
                elif low in ("affects", "affected"):
                    reply_lines = ["You are affected by:", "No affects."]
                elif "cure light" in low:
                    state["mana"] = max(0, state["mana"] - 10)
                    state["hp"] = min(state["hp_max"], state["hp"] + 8)
                    reply_lines = [
                        "You utter the words, 'cure light'.",
                        "Your light wounds mend and your pain ebbs slightly.",
                    ]
                elif "armor" in low:
                    state["mana"] = max(0, state["mana"] - 10)
                    reply_lines = ["You feel someone protecting you."]
                elif low.startswith("kill ") and state["room"] == 1701 and state["rat_alive"]:
                    state["rat_alive"] = False
                    state["hp"] = max(12, state["hp"] - 4)
                    state["xp"] += 120
                    reply_lines = [
                        "Your pound MASSACRES a small cellar rat for 22 damage!",
                        "a small cellar rat is DEAD!!",
                        "You receive 120 experience points.",
                        "You get 15 copper pieces from the corpse of a small cellar rat.",
                    ]
                elif low.startswith("help ") or low in ("areas", "deities", "quests"):
                    reply_lines = ["Syntax: topic."]
                else:
                    reply_lines = ["Ok."]
                for rl in reply_lines:
                    await send_mudlet_line(writer, rl, is_prompt=False)
                await send_mudlet_line(writer, prompt_line(), is_prompt=True)

            stop_mudlet = asyncio.Event()

            async def mock_mudlet_pump(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
                while not stop_mudlet.is_set():
                    read_task = asyncio.create_task(reader.readline())
                    stop_task = asyncio.create_task(stop_mudlet.wait())
                    done, pending = await asyncio.wait(
                        {read_task, stop_task},
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    for p in pending:
                        p.cancel()
                    if stop_task in done and read_task not in done:
                        break
                    raw = read_task.result()
                    if not raw:
                        break
                    pkt = json.loads(raw.decode("utf-8"))
                    if isinstance(pkt, dict) and isinstance(pkt.get("cmd"), str):
                        await handle_mud_command(writer, pkt["cmd"])

            try:
                r_mud, w_mud = await asyncio.open_connection("127.0.0.1", bridge_port)
                pump_task: asyncio.Task[None] | None = None
                try:
                    # Connect as authenticated Mudlet client (enabled=False initially -> safe kill_switch)
                    w_mud.write(
                        (
                            json.dumps(
                                {
                                    "type": "hello",
                                    "transport": "luasocket",
                                    "token": bridge_tok,
                                    "enabled": False,
                                    "kill_switch": True,
                                }
                            )
                            + "\n"
                        ).encode("utf-8")
                    )
                    await w_mud.drain()
                    first_status = json.loads((await asyncio.wait_for(r_mud.readline(), timeout=1.5)).decode("utf-8"))
                    self.assertEqual(first_status.get("type"), "status")
                    self.assertTrue(brain.kill_switch_active)

                    # Mudlet forwards initial already-logged-in prompt, starts pump, then #botstart
                    brain.db.upsert_command_registry(
                        command_name="where", help_verified=True, help_keyword="WHERE"
                    )
                    pump_task = asyncio.create_task(mock_mudlet_pump(r_mud, w_mud))
                    await send_mudlet_line(w_mud, prompt_line(), is_prompt=True)
                    w_mud.write((json.dumps({"type": "control", "action": "botstart"}) + "\n").encode("utf-8"))
                    await w_mud.drain()
                    deadline = asyncio.get_running_loop().time() + 3.0
                    while asyncio.get_running_loop().time() < deadline:
                        if (
                            not brain.kill_switch_active
                            and brain.db.get_character_state().get("room_key")
                            and brain.orchestrator.running
                        ):
                            break
                        await asyncio.sleep(0.02)
                    self.assertFalse(brain.kill_switch_active)
                    self.assertEqual(brain.active_transport_mode(), "luasocket")

                    # Pause background loop cleanly and wait for any in-flight startup task before deterministic step_once loop
                    brain.orchestrator.stop("test_pause", kill_switch=False)
                    if brain.orchestrator._loop_task is not None and not brain.orchestrator._loop_task.done():
                        try:
                            await brain.orchestrator._loop_task
                        except asyncio.CancelledError:
                            pass
                    if brain._startup_task is not None and not brain._startup_task.done():
                        await asyncio.wait_for(brain._startup_task, timeout=2.0)
                    await asyncio.sleep(0.05)

                    # 1. Verify inspected character state strictly populated through Mudlet bridge + CommandGate
                    st = brain.db.get_character_state()
                    self.assertEqual(st["char_name"], "Loriska")
                    self.assertEqual(st["class_name"], "Cleric")
                    self.assertEqual(st["race"], "Human")
                    self.assertEqual(st["level"], 3)
                    self.assertEqual(st["resource_type"], "mana")
                    self.assertEqual(st["room_area"], "Temple of Knat")

                    # 2. Ensure Cleric spells via crawler slist & sync affects
                    await brain.crawler.run_essential_crawl()
                    await brain.combat.sync_affects(force=True)

                    # 3. Run autonomous orchestrator cycles (explore -> find rat -> consider/kill)
                    brain.orchestrator.kill_switch_active = False
                    brain.orchestrator.running = True
                    steps = []
                    for _ in range(8):
                        step_res = await brain.orchestrator.step_once()
                        steps.append(step_res)
                        kills_now = brain.db.conn.execute("SELECT COUNT(*) FROM kill_history").fetchone()[0]
                        if kills_now >= 1:
                            break
                        await asyncio.sleep(0.02)

                    kills_total = brain.db.conn.execute("SELECT COUNT(*) FROM kill_history").fetchone()[0]
                    return {
                        "cmds": list(state["cmds"]),
                        "steps": steps,
                        "char_state": brain.db.get_character_state(),
                        "kills": kills_total,
                        "rooms": brain.db.conn.execute("SELECT COUNT(*) FROM rooms").fetchone()[0],
                        "db_path": cfg.db_path,
                    }
                finally:
                    stop_mudlet.set()
                    if pump_task is not None:
                        await pump_task
                    w_mud.close()
                    try:
                        await w_mud.wait_closed()
                    except Exception:
                        pass
            finally:
                server.close()
                await server.wait_closed()
                await brain.shutdown()
                brain.db.close()

        out = asyncio.run(run_e2e())
        self.assertGreaterEqual(out["kills"], 1, out["steps"])
        self.assertGreaterEqual(out["rooms"], 2)
        self.assertIn("score", out["cmds"])
        self.assertIn("look", out["cmds"])
        self.assertIn("where", out["cmds"])
        self.assertTrue(any(c.startswith("kill ") for c in out["cmds"]), out["cmds"])

        # Verify ZERO secret password or bridge token leakage anywhere in SQLite
        con = sqlite3.connect(out["db_path"])
        try:
            for tbl in ("raw_logs", "command_log", "unknown_lines", "perf_metrics"):
                rows = con.execute(f"SELECT * FROM {tbl}").fetchall()
                joined = json.dumps(rows)
                self.assertNotIn(secret_pw, joined, f"Password leaked in {tbl}")
                self.assertNotIn(bridge_tok, joined, f"Bridge token leaked in {tbl}")
        finally:
            con.close()


class TestPhase4CLiveServerFormatCompatibility(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.clock = FakeClock()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_live_dod_commands_where_equip_affected_practice_and_areas_formats(self) -> None:
        from dod_bot_pkg.combat import CombatEngine
        from dod_bot_pkg.crawler import MasterCrawler
        from dod_bot_pkg.equipment import EquipmentManager
        from dod_bot_pkg.mapper import WorldMapper, parse_where_area
        from dod_bot_pkg.parser import parse_commands_output
        from dod_bot_pkg.skills import SkillsManager
        from dod_bot_pkg.survival import SurvivalPlanner

        db = BotDatabase(str(Path(self.tmp.name) / "live_formats.db"))
        try:
            # 1. `commands` row with SMAUG punctuation shortcuts and long zclient tokens
            cmds = parse_commands_output(
                [
                    "'           ,           .           ;           affected    afk         ",
                    "worth       whisper     yell        zap         zclientgetstatzclientgetskills",
                    "The Avatar of Hilorex utters the word 'nyleav'.",
                ]
            )
            cmd_names = {c["command_name"] for c in cmds}
            self.assertIn("affected", cmd_names)
            self.assertIn("afk", cmd_names)
            self.assertIn("worth", cmd_names)
            self.assertNotIn("Avatar", cmd_names)

            # 2. `where` format: "You are in area Hobgoblin Keep (By Minex/Tank)."
            self.assertEqual(
                parse_where_area(["You are in area Hobgoblin Keep (By Minex/Tank)."], db),
                "Hobgoblin Keep",
            )

            # 3. `equipment`: <worn about body> and "(in superb condition)" prefix
            gate_noop = CommandGate(db, lambda c: asyncio.sleep(0, result=[]), clock=self.clock)
            surv = SurvivalPlanner(db, gate_noop, clock=self.clock)
            eq = EquipmentManager(db, gate_noop, surv, clock=self.clock)
            worn = eq.parse_equipment_output(
                [
                    "You are using:",
                    "<used as light>     (in superb condition)     The eye of Hilorex",
                    "<worn on body>      (in superb condition)     an iron breastplate",
                    "<worn about body>   (in superb condition)     a fine fur cloak",
                    "<wielded>           (in superb condition)     a bone dagger",
                ]
            )
            self.assertEqual(worn["light"], "The eye of Hilorex")
            self.assertEqual(worn["body"], "an iron breastplate")
            self.assertEqual(worn["about"], "a fine fur cloak")
            self.assertEqual(worn["wield"], "a bone dagger")

            # 4. `affected` fallback when `affects` returns `Huh?` and `Affected:  bless` lines
            async def affect_transport(cmd: str) -> list[str]:
                if cmd == "affects":
                    return ["Huh?"]
                if cmd == "affected":
                    return ["Affected:  bless             ", "Affected:  armor             "]
                return []

            gate_aff = CommandGate(db, affect_transport, clock=self.clock)
            combat = CombatEngine(db, gate_aff, surv, clock=self.clock)
            aff_res = asyncio.run(combat.sync_affects(force=True))
            self.assertTrue(aff_res["synced"])
            self.assertEqual(aff_res["buffs"], ["bless", "armor"])
            self.assertEqual(aff_res["unknown_count"], 0)

            # 5. `practice` bracket headers ([SPELLS], [SKILLS], etc.) do not log unknown_lines
            skills = SkillsManager(db, gate_noop, surv)
            prac_res = skills.parse_practice_output(
                [
                    "[SPELLS]",
                    "armor                 0% cause light          19%",
                    "[SKILLS]",
                    "evasive style         0% standard style        0%",
                    "You have 0 practice sessions left.",
                ],
                class_name="Cleric",
                char_name="Loriska",
            )
            self.assertEqual(prac_res["unknown_count"], 0)
            self.assertEqual(prac_res["practice_points"], 0)
            self.assertEqual(prac_res["skills"]["cause light"], 19)

            # 6. `areas` pipe-delimited table
            crawler = MasterCrawler(db, gate_noop)
            crawler._ingest_generic_index_lines(
                "areas",
                [
                    "Author    |             Area                     | Avg | Recommended |",
                    "-------------+--------------------------------------+-----+--------------",
                    "Minex/Tank   | Hobgoblin Keep                       |   4 |    1 -  10  |",
                ],
                [
                    "Author    |             Area                     | Avg | Recommended |",
                    "-------------+--------------------------------------+-----+--------------",
                    "Minex/Tank   | Hobgoblin Keep                       |   4 |    1 -  10  |",
                ],
            )
            hk = db.get_area("Hobgoblin Keep")
            self.assertIsNotNone(hk)
            assert hk is not None
            self.assertEqual(hk["avg_mob_level"], 4)
            self.assertEqual(hk["rec_min_level"], 1)
            self.assertEqual(hk["rec_max_level"], 10)

            # 7. Room promotion from provisional Unknown Area -> Hobgoblin Keep without FK error
            async def map_transport(cmd: str) -> list[str]:
                if cmd == "look":
                    return ["Underground Hideout", "Cramped rock walls.", "Exits: south", "[41/41hp 30/129m 220/220mv Room: <#1716> ] >"]
                if cmd == "where":
                    return ["You are in area Hobgoblin Keep (By Minex/Tank)."]
                return []

            gate_map = CommandGate(db, map_transport, clock=self.clock)
            mapper = WorldMapper(db, gate_map, clock=self.clock)
            db.update_character_vitals(room_vnum=1716, prompt_has_vnum=1)
            rk_init = asyncio.run(mapper.sync_current_room())
            self.assertEqual(rk_init, "1716::Underground Hideout::Unknown Area")
            db.upsert_command_registry(command_name="where", help_verified=True, help_keyword="WHERE")
            rk_promo = asyncio.run(mapper.sync_current_room())
            self.assertEqual(rk_promo, "1716::Underground Hideout::Hobgoblin Keep")
            self.assertIsNone(db.get_room("1716::Underground Hideout::Unknown Area"))
        finally:
            db.close()


if __name__ == "__main__":
    unittest.main()
