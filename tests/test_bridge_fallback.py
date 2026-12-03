import asyncio
import json
import re
import tempfile
import unittest
from pathlib import Path
from typing import Any
from urllib import request

from dod_bot_pkg.brain import BotBrain
from dod_bot_pkg.config import BotConfig


ROOT = Path(__file__).resolve().parent.parent
BRIDGE_LUA = ROOT / "mudlet" / "dod_bot_bridge.lua"
WINDOWS_INSTALL = ROOT / "docs" / "WINDOWS_INSTALL.md"


class FakeClock:
    def __init__(self, t: float = 100.0) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t

    def advance(self, sec: float) -> None:
        self.t += sec


def _http_call(
    port: int, method: str, path: str, body: dict[str, Any] | None = None
) -> tuple[int, dict[str, Any]]:
    url = f"http://127.0.0.1:{port}{path}"
    data = None
    headers: dict[str, str] = {}
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = request.Request(url, data=data, headers=headers, method=method)
    with request.urlopen(req, timeout=3.0) as resp:
        raw = resp.read().decode("utf-8")
        return resp.status, json.loads(raw)


class TestBridgeHttpFallbackAndCoexistence(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.clock = FakeClock()
        self.cfg = BotConfig(
            db_path=str(Path(self.tmp.name) / "bridge.db"),
            profiles_path=str(Path(self.tmp.name) / "missing_profiles.json"),
            non_combat_min_delay=0.0,
            non_combat_max_delay=0.0,
        )
        self.brain = BotBrain(self.cfg, clock=self.clock)

    def tearDown(self) -> None:
        self.brain.db.close()
        self.tmp.cleanup()

    def test_http_fallback_lifecycle_commandgate_and_luasocket_coexistence(self) -> None:
        async def scenario() -> None:
            server = await asyncio.start_server(self.brain.handle_client, "127.0.0.1", 0)
            port = server.sockets[0].getsockname()[1]
            try:
                # 1. Health check before any client connects
                status, health = await asyncio.to_thread(_http_call, port, "GET", "/bridge/health")
                self.assertEqual(status, 200)
                self.assertTrue(health["ok"])
                self.assertEqual(health["service"], "dod_brain")
                self.assertFalse(health["connected"])
                self.assertEqual(health["transport_mode"], "disconnected")
                self.assertTrue(health["kill_switch"])

                # 2. HTTP fallback handshake
                status, conn_resp = await asyncio.to_thread(
                    _http_call,
                    port,
                    "POST",
                    "/bridge/connect",
                    {
                        "type": "hello",
                        "session_id": "mudlet-test-1",
                        "transport": "mudlet_http",
                        "enabled": False,
                        "kill_switch": False,
                        "existing_mudlet_rooms": {"100": {"title": "Recall", "bot_created": False}},
                    },
                )
                self.assertEqual(status, 200)
                self.assertTrue(conn_resp["ok"])
                self.assertEqual(conn_resp["transport"], "http")
                self.assertTrue(any(m.get("type") == "status" for m in conn_resp["outbound"]))

                _, health2 = await asyncio.to_thread(_http_call, port, "GET", "/bridge/health")
                self.assertTrue(health2["connected"])
                self.assertEqual(health2["transport_mode"], "http")
                self.assertEqual(health2["session_id"], "mudlet-test-1")

                # 3. Ping / pong round trip over HTTP push
                _, ping_resp = await asyncio.to_thread(
                    _http_call,
                    port,
                    "POST",
                    "/bridge/push",
                    {
                        "session_id": "mudlet-test-1",
                        "packets": [{"type": "control", "action": "ping"}],
                    },
                )
                self.assertTrue(
                    any(m.get("type") == "control" and m.get("action") == "pong" for m in ping_resp["outbound"])
                )

                # 4. Stale session poll must not steal packets for active session
                self.brain.kill_switch_active = False
                await self.brain._write_json({"type": "status", "state": "RUNNING", "kill_switch": False})
                _, stale_poll = await asyncio.to_thread(
                    _http_call, port, "GET", "/bridge/poll?session=old-stale-session&wait=0.05"
                )
                self.assertTrue(stale_poll.get("stale_session"))
                self.assertEqual(stale_poll["outbound"], [])

                # Active session poll receives the queued packet
                _, active_poll = await asyncio.to_thread(
                    _http_call, port, "GET", "/bridge/poll?session=mudlet-test-1&wait=0.2"
                )
                self.assertTrue(any(m.get("type") == "status" for m in active_poll["outbound"]))

                # 5. End-to-end CommandGate -> HTTP /bridge/poll -> MUD reply -> HTTP /bridge/push
                gate_task = asyncio.create_task(self.brain.gate.send("look"))
                _, poll_cmd = await asyncio.to_thread(
                    _http_call, port, "GET", "/bridge/poll?session=mudlet-test-1&wait=0.5"
                )
                cmds = [m["cmd"] for m in poll_cmd["outbound"] if "cmd" in m]
                self.assertIn("look", cmds)

                _, push_reply = await asyncio.to_thread(
                    _http_call,
                    port,
                    "POST",
                    "/bridge/push",
                    {
                        "session_id": "mudlet-test-1",
                        "packets": [
                            {"type": "line", "raw_ansi": "Town Square", "plain": "Town Square", "is_prompt": False},
                            {
                                "type": "line",
                                "raw_ansi": "[120/120hp 80/80m 100/100mv Room: <#3001> ] >",
                                "plain": "[120/120hp 80/80m 100/100mv Room: <#3001> ] >",
                                "is_prompt": True,
                            },
                        ],
                    },
                )
                self.assertTrue(push_reply["ok"])
                captured = await asyncio.wait_for(gate_task, timeout=1.5)
                self.assertEqual(captured.outcome, "ok")
                self.assertIn("Town Square", captured.lines)
                st = self.brain.db.get_character_state()
                self.assertEqual(st["hp_cur"], 120)
                self.assertEqual(st["room_vnum"], 3001)

                # 6. #botstop engages kill switch immediately
                _, stop_resp = await asyncio.to_thread(
                    _http_call,
                    port,
                    "POST",
                    "/bridge/push",
                    {
                        "session_id": "mudlet-test-1",
                        "packets": [{"type": "control", "action": "botstop", "reason": "#botstop"}],
                    },
                )
                self.assertTrue(self.brain.kill_switch_active)
                self.assertTrue(
                    any(m.get("kill_switch") is True and m.get("state") == "STOPPED" for m in stop_resp["outbound"])
                )

                # 7. Disconnect cleans up HTTP session
                _, disc_resp = await asyncio.to_thread(
                    _http_call, port, "POST", "/bridge/disconnect", {"session_id": "mudlet-test-1"}
                )
                self.assertTrue(disc_resp["ok"])
                _, health3 = await asyncio.to_thread(_http_call, port, "GET", "/bridge/health")
                self.assertFalse(health3["connected"])
                self.assertEqual(health3["transport_mode"], "disconnected")

                # 8. Raw LuaSocket TCP JSON-lines client works on the exact same port
                reader, writer = await asyncio.open_connection("127.0.0.1", port)
                try:
                    writer.write((json.dumps({"type": "hello", "enabled": False, "kill_switch": True}) + "\n").encode())
                    await writer.drain()
                    first_line = await asyncio.wait_for(reader.readline(), timeout=1.5)
                    first_msg = json.loads(first_line.decode("utf-8"))
                    self.assertEqual(first_msg.get("type"), "status")

                    _, health4 = await asyncio.to_thread(_http_call, port, "GET", "/bridge/health")
                    self.assertTrue(health4["connected"])
                    self.assertEqual(health4["transport_mode"], "luasocket")

                    writer.write((json.dumps({"type": "control", "action": "ping"}) + "\n").encode())
                    await writer.drain()
                    pong_msg = None
                    for _ in range(5):
                        nxt = await asyncio.wait_for(reader.readline(), timeout=1.5)
                        parsed = json.loads(nxt.decode("utf-8"))
                        if parsed.get("action") == "pong":
                            pong_msg = parsed
                            break
                    self.assertIsNotNone(pong_msg)
                finally:
                    writer.close()
                    await writer.wait_closed()
                    await asyncio.sleep(0.05)
            finally:
                server.close()
                await server.wait_closed()

        asyncio.run(scenario())

    def test_http_bridge_heartbeat_expires_after_15s_while_tcp_remains_valid(self) -> None:
        # Setting _http_session_active alone without a heartbeat must not count as connected
        self.brain._http_session_active = True
        self.assertFalse(self.brain.is_bridge_connected())
        self.assertEqual(self.brain.get_diagnostics()["transport_mode"], "none")

        async def scenario() -> None:
            server = await asyncio.start_server(self.brain.handle_client, "127.0.0.1", 0)
            port = server.sockets[0].getsockname()[1]
            try:
                _, conn_resp = await asyncio.to_thread(
                    _http_call,
                    port,
                    "POST",
                    "/bridge/connect",
                    {
                        "type": "hello",
                        "session_id": "hb-test-1",
                        "enabled": False,
                        "kill_switch": False,
                    },
                )
                self.assertTrue(conn_resp["ok"])
                self.assertTrue(self.brain.is_bridge_connected())

                # Within 15s window -> connected
                self.clock.advance(14.5)
                self.assertTrue(self.brain.is_bridge_connected())
                _, h_ok = await asyncio.to_thread(_http_call, port, "GET", "/bridge/health")
                self.assertTrue(h_ok["connected"])
                self.assertEqual(h_ok["transport_mode"], "http")

                # Past 15s timeout -> expired
                self.clock.advance(1.0)
                self.assertFalse(self.brain.is_bridge_connected())
                self.assertEqual(self.brain.get_diagnostics()["transport_mode"], "none")
                _, h_stale = await asyncio.to_thread(_http_call, port, "GET", "/bridge/health")
                self.assertFalse(h_stale["connected"])
                self.assertEqual(h_stale["transport_mode"], "disconnected")

                # Poll heartbeat revives HTTP connectivity
                _, poll_resp = await asyncio.to_thread(
                    _http_call, port, "GET", "/bridge/poll?session=hb-test-1&wait=0.0"
                )
                self.assertTrue(poll_resp["connected"])
                self.assertTrue(self.brain.is_bridge_connected())

                # Even if HTTP goes stale again, an open TCP writer stays connected
                self.clock.advance(20.0)
                self.assertFalse(self.brain._is_http_bridge_active())

                class _FakeWriter:
                    def is_closing(self) -> bool:
                        return False

                self.brain.writer = _FakeWriter()  # type: ignore[assignment]
                self.assertTrue(self.brain.is_bridge_connected())
                self.assertEqual(self.brain.get_diagnostics()["transport_mode"], "luasocket")
            finally:
                self.brain.writer = None
                server.close()
                await server.wait_closed()

        asyncio.run(scenario())

    def test_multi_chunk_slist_hlist_idle_reset_pager_and_non_newline_prompt(self) -> None:
        async def scenario() -> None:
            # Set short idle timeout (0.20s) so streaming across multiple 0.11s chunks
            # exceeds total single-idle budget (3 * 0.11s = 0.33s > 0.20s), proving idle reset!
            self.brain.capture_idle_timeout = 0.20
            self.brain.capture_max_timeout = 5.0

            server = await asyncio.start_server(self.brain.handle_client, "127.0.0.1", 0)
            port = server.sockets[0].getsockname()[1]
            try:
                _, conn_resp = await asyncio.to_thread(
                    _http_call,
                    port,
                    "POST",
                    "/bridge/connect",
                    {
                        "type": "hello",
                        "session_id": "mudlet-stream-1",
                        "transport": "mudlet_http",
                        "enabled": False,
                        "kill_switch": False,
                    },
                )
                self.assertTrue(conn_resp["ok"])
                self.brain.kill_switch_active = False

                with self.assertNoLogs("dod_brain", level="WARNING"):
                    # A) Multi-chunk slist Mage ending in non-newline <26hp 282psi 110mv (day) > prompt
                    gate_task = asyncio.create_task(self.brain.gate.send("slist Mage"))
                    _, poll1 = await asyncio.to_thread(
                        _http_call, port, "GET", "/bridge/poll?session=mudlet-stream-1&wait=0.5"
                    )
                    self.assertIn("slist Mage", [m.get("cmd") for m in poll1["outbound"]])

                    chunks = [
                        ["Skill   1: dagger           ( 85%)", "Spell   1: armor            ( 95%)"],
                        ["Spell   2: magic missile    ( 95%)", "Spell   3: detect magic     ( 90%)"],
                        ["Spell   4: chill touch      ( 95%)", "Spell   5: invisibility     ( 88%)"],
                    ]
                    for chunk in chunks:
                        await asyncio.sleep(0.11)
                        await asyncio.to_thread(
                            _http_call,
                            port,
                            "POST",
                            "/bridge/push",
                            {
                                "session_id": "mudlet-stream-1",
                                "packets": [
                                    {"type": "line", "raw_ansi": line, "plain": line, "is_prompt": False}
                                    for line in chunk
                                ],
                            },
                        )

                    # Send non-newline prompt boundary (even if Mudlet only flagged via text pattern)
                    await asyncio.sleep(0.11)
                    await asyncio.to_thread(
                        _http_call,
                        port,
                        "POST",
                        "/bridge/push",
                        {
                            "session_id": "mudlet-stream-1",
                            "packets": [
                                {
                                    "type": "line",
                                    "raw_ansi": "<26hp 282psi 110mv (day) >",
                                    "plain": "<26hp 282psi 110mv (day) >",
                                    "is_prompt": True,
                                }
                            ],
                        },
                    )
                    slist_res = await asyncio.wait_for(gate_task, timeout=1.5)
                    self.assertEqual(slist_res.outcome, "ok")
                    self.assertEqual(len(slist_res.lines), 6)
                    self.assertTrue(any("invisibility" in l for l in slist_res.lines))

                    # B) Multi-page hlist with [Press Enter to continue] pager prompt (is_prompt=True from GA)
                    hlist_task = asyncio.create_task(self.brain.gate.send("hlist 0 100"))
                    _, poll2 = await asyncio.to_thread(
                        _http_call, port, "GET", "/bridge/poll?session=mudlet-stream-1&wait=0.5"
                    )
                    self.assertIn("hlist 0 100", [m.get("cmd") for m in poll2["outbound"]])

                    _, pager_push_resp = await asyncio.to_thread(
                        _http_call,
                        port,
                        "POST",
                        "/bridge/push",
                        {
                            "session_id": "mudlet-stream-1",
                            "packets": [
                                {"type": "line", "raw_ansi": "Help Topics in level range 0 to 100:", "plain": "Help Topics in level range 0 to 100:", "is_prompt": False},
                                {"type": "line", "raw_ansi": "0 ARMOR", "plain": "0 ARMOR", "is_prompt": False},
                                {"type": "line", "raw_ansi": "[Press Enter to continue]", "plain": "[Press Enter to continue]", "is_prompt": True, "is_pager": True},
                            ],
                        },
                    )

                    # Capture must NOT close yet; Python must send empty allow_empty command to advance pager
                    await asyncio.sleep(0.05)
                    self.assertFalse(hlist_task.done())
                    pager_outbound = list(pager_push_resp.get("outbound", []))
                    if not any(m.get("cmd") == "" and m.get("allow_empty") is True for m in pager_outbound):
                        _, pager_poll = await asyncio.to_thread(
                            _http_call, port, "GET", "/bridge/poll?session=mudlet-stream-1&wait=0.3"
                        )
                        pager_outbound.extend(pager_poll.get("outbound", []))
                    self.assertTrue(
                        any(m.get("cmd") == "" and m.get("allow_empty") is True for m in pager_outbound)
                    )

                    # Page 2 + final non-newline prompt closes capture cleanly (even if is_prompt hint is False)
                    await asyncio.to_thread(
                        _http_call,
                        port,
                        "POST",
                        "/bridge/push",
                        {
                            "session_id": "mudlet-stream-1",
                            "packets": [
                                {"type": "line", "raw_ansi": "0 RECALL", "plain": "0 RECALL", "is_prompt": False},
                                {"type": "line", "raw_ansi": "2 pages found.", "plain": "2 pages found.", "is_prompt": False},
                                {"type": "line", "raw_ansi": "<26hp 282psi 110mv (night) >", "plain": "<26hp 282psi 110mv (night) >", "is_prompt": False},
                            ],
                        },
                    )
                    hlist_res = await asyncio.wait_for(hlist_task, timeout=1.5)
                    self.assertEqual(hlist_res.outcome, "ok")
                    self.assertIn("0 ARMOR", hlist_res.lines)
                    self.assertIn("0 RECALL", hlist_res.lines)
                    self.assertNotIn("[Press Enter to continue]", hlist_res.lines)

                # C) Truly silent command (no chunks arriving) times out cleanly after capture_idle_timeout
                self.brain.capture_idle_timeout = 0.08
                with self.assertLogs("dod_brain", level="WARNING") as cm:
                    silent_task = asyncio.create_task(self.brain.gate.send("help nonexistent_quiet_cmd"))
                    _, poll_quiet = await asyncio.to_thread(
                        _http_call, port, "GET", "/bridge/poll?session=mudlet-stream-1&wait=0.3"
                    )
                    self.assertIn("help nonexistent_quiet_cmd", [m.get("cmd") for m in poll_quiet["outbound"]])
                    silent_res = await asyncio.wait_for(silent_task, timeout=1.5)
                self.assertEqual(silent_res.lines, [])
                self.assertTrue(any("Command capture timed out for: help nonexistent_quiet_cmd" in msg for msg in cm.output))
            finally:
                server.close()
                await server.wait_closed()

        asyncio.run(scenario())


class TestBridgeLuaAndDocsConsistency(unittest.TestCase):
    def test_lua_bridge_diagnostics_http_fallback_and_lua51_compatibility(self) -> None:
        lua_src = BRIDGE_LUA.read_text(encoding="utf-8")
        doc_src = WINDOWS_INSTALL.read_text(encoding="utf-8")

        # Required LuaSocket diagnostics & search path setup
        for token in (
            "configureLuaPaths",
            "diagnoseLuaSocket",
            "printDiagnostics",
            "package.path",
            "package.cpath",
            "socket/core.",
            "dodBot.luaSocketDir",
        ):
            self.assertIn(token, lua_src)

        # Required Mudlet HTTP fallback symbols & endpoints
        for token in (
            "postHTTP",
            "getHTTP",
            "sysPostHttpDone",
            "sysPostHttpError",
            "sysGetHttpDone",
            "sysGetHttpError",
            "/bridge/connect",
            "/bridge/push",
            "/bridge/poll",
            "/bridge/health",
            "/bridge/disconnect",
            "checkConnection",
        ):
            self.assertIn(token, lua_src)

        # All aliases must exist in both dod_bot_bridge.lua and WINDOWS_INSTALL.md
        for alias in (
            "#botconnect",
            "#botcheck",
            "#botdiag",
            "#botstart",
            "#botstop",
            "#botrestoreprompt",
            "#botstatus",
        ):
            self.assertIn(alias, lua_src)
            self.assertIn(alias, doc_src)

        # WINDOWS_INSTALL.md must document HTTP fallback and Lua 5.1 DLL cause
        self.assertIn("/bridge/health", doc_src)
        self.assertIn("socket/core.dll", doc_src)
        self.assertIn("Lua 5.1", doc_src)
        self.assertIn("dodBot.checkConnection()", doc_src)
        self.assertIn("dodBot.printDiagnostics()", doc_src)

        # Guard against dotted-string registerAnonymousEventHandler lookup bugs in Mudlet
        self.assertNotIn('"dodBot.onHttpPostDone"', lua_src)
        self.assertNotIn('"dodBot.onHttpGetDone"', lua_src)
        self.assertIn("httpConnectTimerId", lua_src)
        self.assertIn("postHttpJson", lua_src)
        self.assertIn("tempPromptTrigger", lua_src)
        self.assertIn("checkTailPrompt", lua_src)
        self.assertIn("scheduleTailPromptCheck", lua_src)
        self.assertIn("isPromptLineText", lua_src)
        self.assertIn("isPagerPromptText", lua_src)
        self.assertIn("DOD_BRIDGE_TOKEN", lua_src)
        self.assertIn("session_token", lua_src)
        self.assertIn("stale_session", lua_src)
        self.assertIn("unauthorized", lua_src)
        self.assertIn("scheduleLuaSocketHeartbeat", lua_src)
        self.assertIn("_inFlightHttpBatch", lua_src)
        self.assertIn("getHttpJson", lua_src)
        self.assertIn("tailFollowupTimerId", lua_src)
        self.assertIn("tempTimer(0.55", lua_src)

        # Guard against Lua 5.2+ syntax unsupported in Mudlet 5.0.2 (Lua 5.1)
        self.assertIsNone(re.search(r"\bgoto\b", lua_src))
        self.assertNotIn("table.unpack", lua_src)

    def test_starter_prompt_from_screenshot_updates_brain_vitals(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        try:
            cfg = BotConfig(
                db_path=str(Path(tmp.name) / "starter.db"),
                profiles_path=str(Path(tmp.name) / "missing_profiles.json"),
                non_combat_min_delay=0.0,
                non_combat_max_delay=0.0,
            )
            brain = BotBrain(cfg, clock=FakeClock())
            try:
                brain.on_incoming_line(
                    "<26hp 282psi 110mv (day) >",
                    "<26hp 282psi 110mv (day) >",
                    is_prompt_hint=True,
                )
                st = brain.db.get_character_state()
                self.assertEqual(st["hp_cur"], 26)
                self.assertEqual(st["resource_cur"], 282)
                self.assertEqual(st["resource_type"], "psi")
                self.assertEqual(st["mv_cur"], 110)
                self.assertEqual(st["time_of_day"], "day")
            finally:
                brain.db.close()
        finally:
            tmp.cleanup()

    def test_lua_is_prompt_line_text_matches_reordered_bot_tokens(self) -> None:
        lua_src = BRIDGE_LUA.read_text(encoding="utf-8")
        self.assertIn("isPromptLineText", lua_src)
        # Ensure old rigid `room:<#%d+>%s*%]%s*>$` trailing-only requirement is gone
        self.assertNotIn('^%[bot|.+room:<#%d+>%s*%]%s*>$', lua_src)
        self.assertNotIn('^<botf|.+room:<#%d+> opp:.*>$', lua_src)
        # Verify flexible patterns match all Style:%S / Flags:%A / Room:<#%d> / Opp:... combinations
        self.assertIn('^%[bot|%d+/%d+hp%s+.-%d+/%d+mv.-%]%s*>$', lua_src)
        self.assertIn('^<botf|%d+/%d+hp%s+.-%d+/%d+mv.-opp:.*>$', lua_src)

        # Validate equivalent regexes against live prompt combinations
        bot_pat = re.compile(r"^\[bot\|\d+/\d+hp\s+.*?\d+/\d+mv.*?\]\s*>$")
        botf_pat = re.compile(r"^<botf\|\d+/\d+hp\s+.*?\d+/\d+mv.*?(?:opp:.*)?>$")
        for sample in (
            "[BOT|26/26hp 120/120m 0/0bp 110/110mv 250 100/500 day Room:<#1730> Style:standard Flags:none] >",
            "[BOT|26/26hp 120/120m 0/0bp 110/110mv 250 100/500 day Style:aggressive Flags:HS Room:<#1730>] >",
            "[BOT|26/26hp 120/120m 0/0bp 110/110mv 250 100/500 day Style:aggressive Flags:HS] >",
        ):
            self.assertRegex(sample.lower(), bot_pat)
        for sample in (
            "<BOTF|26/26hp 120/120m 0/0bp 110/110mv 250 100/500 day Room:<#1730> Style:aggressive Flags:HS Opp:bleeding>",
            "<BOTF|26/26hp 120/120m 0/0bp 110/110mv 250 100/500 day Opp:bleeding Style:aggressive Flags:HS Room:<#1730>>",
            "<BOTF|26/26hp 120/120m 0/0bp 110/110mv 250 100/500 day Style:aggressive Flags:HS Opp:bleeding>",
        ):
            self.assertRegex(sample.lower(), botf_pat)


if __name__ == "__main__":
    unittest.main()
