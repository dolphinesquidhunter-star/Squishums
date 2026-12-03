"""Operational Mudlet-only bridge tests covering auth, session safety, lifecycle,
CommandGate protections, and Level 3 Cleric (`Loriska`) character/room inspection.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any
from urllib import error as urllib_error
from urllib import request

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from dod_bot_pkg.brain import BotBrain
from dod_bot_pkg.command_gate import FailedActionError
from dod_bot_pkg.config import BotConfig


class FakeClock:
    def __init__(self, t: float = 500.0) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t

    def advance(self, sec: float) -> None:
        self.t += sec


def _http_call(
    port: int,
    method: str,
    path: str,
    body: dict[str, Any] | None = None,
    *,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, Any]]:
    url = f"http://127.0.0.1:{port}{path}"
    data = None
    req_headers: dict[str, str] = dict(headers or {})
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        req_headers["Content-Type"] = "application/json"
    req = request.Request(url, data=data, headers=req_headers, method=method)
    try:
        with request.urlopen(req, timeout=3.0) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib_error.HTTPError as exc:
        raw = exc.read().decode("utf-8")
        return exc.code, json.loads(raw)


class TestMudletBridgeOperational(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.clock = FakeClock()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_http_bridge_token_auth_session_ownership_and_reconnect_lifecycle(self) -> None:
        bridge_tok = "BridgeOpSecret_9988"
        cfg = BotConfig(
            db_path=str(Path(self.tmp.name) / "http_auth.db"),
            profiles_path=str(Path(self.tmp.name) / "missing_profiles.json"),
            bridge_token=bridge_tok,
            non_combat_min_delay=0.0,
            non_combat_max_delay=0.0,
        )
        brain = BotBrain(cfg, clock=self.clock)

        async def scenario() -> None:
            server = await asyncio.start_server(brain.handle_client, "127.0.0.1", 0)
            port = server.sockets[0].getsockname()[1]
            try:
                with self.assertLogs("dod_brain", level=logging.INFO) as cm:
                    # 1. /bridge/health unauthenticated hides session_id
                    st, h_unauth = await asyncio.to_thread(_http_call, port, "GET", "/bridge/health")
                    self.assertEqual(st, 200)
                    self.assertTrue(h_unauth["auth_required"])
                    self.assertEqual(h_unauth["connection_mode"], "mudlet")
                    self.assertNotIn("session_id", h_unauth)

                    # 2. Unauthenticated or wrong-token /bridge/connect rejected (401)
                    st_bad1, res_bad1 = await asyncio.to_thread(
                        _http_call, port, "POST", "/bridge/connect", {"type": "hello"}
                    )
                    self.assertEqual(st_bad1, 401)
                    self.assertEqual(res_bad1.get("error"), "unauthorized")

                    st_bad2, res_bad2 = await asyncio.to_thread(
                        _http_call,
                        port,
                        "POST",
                        "/bridge/connect",
                        {"type": "hello", "token": "wrong_tok"},
                    )
                    self.assertEqual(st_bad2, 401)
                    self.assertEqual(res_bad2.get("error"), "unauthorized")
                    self.assertEqual(brain.active_transport_mode(), "none")

                    # 3. Valid /bridge/connect via X-Bridge-Token issues high-entropy session_id + session_token
                    st_ok, conn = await asyncio.to_thread(
                        _http_call,
                        port,
                        "POST",
                        "/bridge/connect",
                        {
                            "type": "hello",
                            "session_id": "caller-supplied-ignored-when-auth",
                            "enabled": False,
                            "kill_switch": True,
                        },
                        headers={"X-Bridge-Token": bridge_tok},
                    )
                    self.assertEqual(st_ok, 200)
                    self.assertTrue(conn["ok"])
                    sid = conn["session_id"]
                    stok = conn["session_token"]
                    self.assertNotEqual(sid, "caller-supplied-ignored-when-auth")
                    self.assertTrue(len(stok) >= 16)
                    self.assertEqual(brain.active_transport_mode(), "http")

                    # Authenticated /bridge/health includes session_id
                    _, h_auth = await asyncio.to_thread(
                        _http_call,
                        port,
                        "GET",
                        "/bridge/health",
                        headers={"Authorization": f"Bearer {bridge_tok}"},
                    )
                    self.assertTrue(h_auth["connected"])
                    self.assertEqual(h_auth["session_id"], sid)

                    # 4. /bridge/push with mismatched session_id cannot hijack active session (409)
                    st_hijack, hijack_resp = await asyncio.to_thread(
                        _http_call,
                        port,
                        "POST",
                        "/bridge/push",
                        {"session_id": "attacker-session", "packets": [{"type": "control", "action": "ping"}]},
                        headers={"X-Session-Token": stok},
                    )
                    self.assertEqual(st_hijack, 409)
                    self.assertTrue(hijack_resp.get("stale_session"))

                    # /bridge/push without token/session_token rejected (401)
                    st_noauth, _ = await asyncio.to_thread(
                        _http_call,
                        port,
                        "POST",
                        "/bridge/push",
                        {"session_id": sid, "packets": [{"type": "control", "action": "ping"}]},
                    )
                    self.assertEqual(st_noauth, 401)

                    # Valid push using session_token works for ping/pong heartbeat
                    st_ping, ping_resp = await asyncio.to_thread(
                        _http_call,
                        port,
                        "POST",
                        "/bridge/push",
                        {"session_id": sid, "packets": [{"type": "control", "action": "ping"}]},
                        headers={"X-Session-Token": stok},
                    )
                    self.assertEqual(st_ping, 200)
                    self.assertTrue(
                        any(m.get("action") == "pong" for m in ping_resp.get("outbound", []))
                    )

                    # 5. Stale /bridge/disconnect with wrong session_id must NOT drop active session
                    st_sd, sd_resp = await asyncio.to_thread(
                        _http_call,
                        port,
                        "POST",
                        "/bridge/disconnect",
                        {"session_id": "stale-old-session"},
                        headers={"X-Session-Token": stok},
                    )
                    self.assertEqual(st_sd, 200)
                    self.assertTrue(sd_resp.get("stale_session"))
                    self.assertEqual(brain.active_transport_mode(), "http")

                    # 6. Genuine disconnect cleans up and prevents resurrecting old session_id
                    st_disc, disc_resp = await asyncio.to_thread(
                        _http_call,
                        port,
                        "POST",
                        "/bridge/disconnect",
                        {"session_id": sid},
                        headers={"X-Session-Token": stok},
                    )
                    self.assertEqual(st_disc, 200)
                    self.assertTrue(disc_resp["ok"])
                    self.assertEqual(brain.active_transport_mode(), "none")
                    self.assertTrue(brain.kill_switch_active)

                    st_resurrect, res_resurrect = await asyncio.to_thread(
                        _http_call,
                        port,
                        "POST",
                        "/bridge/push",
                        {"session_id": sid, "packets": [{"type": "control", "action": "ping"}]},
                        headers={"X-Bridge-Token": bridge_tok},
                    )
                    self.assertEqual(st_resurrect, 409)
                    self.assertTrue(res_resurrect.get("stale_session"))

                    # 7. Safe reconnect issues new session_id + session_token
                    st_re, re_conn = await asyncio.to_thread(
                        _http_call,
                        port,
                        "POST",
                        "/bridge/connect",
                        {"type": "hello", "enabled": False, "kill_switch": True},
                        headers={"X-Bridge-Token": bridge_tok},
                    )
                    self.assertEqual(st_re, 200)
                    self.assertNotEqual(re_conn["session_id"], sid)
                    self.assertNotEqual(re_conn["session_token"], stok)
                    self.assertEqual(brain.active_transport_mode(), "http")

                # Verify zero token leakage in brain logs
                joined_logs = "\n".join(cm.output)
                self.assertNotIn(bridge_tok, joined_logs)
                self.assertNotIn(stok, joined_logs)
            finally:
                server.close()
                await server.wait_closed()
                await brain.shutdown()
                brain.db.close()

        asyncio.run(scenario())

    def test_luasocket_auth_heartbeat_observation_commandgate_and_loriska_identity(self) -> None:
        bridge_tok = "LuaTcpToken_4455"
        profiles_path = Path(self.tmp.name) / "dod_profiles.json"
        profiles_path.write_text(
            json.dumps(
                {
                    "active_character": "loriska",
                    "credentials_file": "missing_creds.json",
                    "profiles": {"loriska": {"name": "Loriska", "preferred_prompt_style": "bot"}},
                }
            ),
            encoding="utf-8",
        )
        cfg = BotConfig(
            db_path=str(Path(self.tmp.name) / "luasocket_op.db"),
            profiles_path=str(profiles_path),
            bridge_token=bridge_tok,
            non_combat_min_delay=0.0,
            non_combat_max_delay=0.0,
        )
        brain = BotBrain(cfg, clock=self.clock)
        brain.capture_idle_timeout = 1.5
        brain.capture_post_line_idle_timeout = 0.25

        # Direct unit check on score header fallback for `Score for Loriska the Cleric, level 3`
        parsed_hdr = brain.supplies.parse_score_stats(
            [
                "Score for Loriska the Cleric, level 3",
                "Hp: 34/34   Mana: 112/112   Move: 100/100",
            ]
        )
        self.assertEqual(parsed_hdr["char_name"], "Loriska")
        self.assertEqual(parsed_hdr["class_name"], "Cleric")
        self.assertEqual(parsed_hdr["level"], 3)
        brain.db.update_character_vitals(char_name=None, class_name=None, level=None)

        async def scenario() -> None:
            server = await asyncio.start_server(brain.handle_client, "127.0.0.1", 0)
            port = server.sockets[0].getsockname()[1]
            try:
                # 1. Unauthorized LuaSocket connection receives error and closes without affecting brain
                r_bad, w_bad = await asyncio.open_connection("127.0.0.1", port)
                w_bad.write((json.dumps({"type": "hello", "token": "wrong"}) + "\n").encode("utf-8"))
                await w_bad.drain()
                err_msg = json.loads((await asyncio.wait_for(r_bad.readline(), timeout=1.5)).decode("utf-8"))
                self.assertEqual(err_msg, {"type": "error", "error": "unauthorized"})
                eof_bad = await asyncio.wait_for(r_bad.readline(), timeout=1.5)
                self.assertEqual(eof_bad, b"")
                w_bad.close()
                await w_bad.wait_closed()
                self.assertEqual(brain.active_transport_mode(), "none")

                # 2. Authorized non-hello first packet rejected with hello_required
                r_nh, w_nh = await asyncio.open_connection("127.0.0.1", port)
                w_nh.write((json.dumps({"type": "control", "action": "ping", "token": bridge_tok}) + "\n").encode("utf-8"))
                await w_nh.drain()
                nh_msg = json.loads((await asyncio.wait_for(r_nh.readline(), timeout=1.5)).decode("utf-8"))
                self.assertEqual(nh_msg, {"type": "error", "error": "hello_required"})
                w_nh.close()
                await w_nh.wait_closed()

                # 3. Authorized LuaSocket Mudlet connection + heartbeat + harmless CommandGate inspection
                r1, w1 = await asyncio.open_connection("127.0.0.1", port)
                sent_cmds: list[str] = []
                stop_pump = asyncio.Event()

                async def mudlet_responder(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
                    while not stop_pump.is_set():
                        rt = asyncio.create_task(reader.readline())
                        st_evt = asyncio.create_task(stop_pump.wait())
                        done, pending = await asyncio.wait({rt, st_evt}, return_when=asyncio.FIRST_COMPLETED)
                        for p in pending:
                            p.cancel()
                        if st_evt in done and rt not in done:
                            break
                        raw = rt.result()
                        if not raw:
                            break
                        pkt = json.loads(raw.decode("utf-8"))
                        if pkt.get("action") == "pong":
                            continue
                        cmd = pkt.get("cmd")
                        if not isinstance(cmd, str):
                            continue
                        sent_cmds.append(cmd)
                        low = cmd.strip().lower()
                        if low == "score":
                            lines = [
                                "Score for Loriska the Cleric, level 3",
                                "Race : Human   Alignment : Good (350)",
                                "Hp: 34/34   Mana: 112/112   Move: 100/100",
                            ]
                        elif low == "equipment":
                            lines = ["You are using:", "<wielded>           a wooden mace"]
                        elif low == "inventory":
                            lines = ["You are carrying:", "     a waterskin"]
                        elif low == "look":
                            lines = [
                                "Temple Altar",
                                "Candles illuminate the quiet stone sanctuary.",
                                "Exits: south",
                                "[34/34hp 112/112m 100/100mv Room: <#1700> ] >",
                            ]
                        elif low == "where":
                            lines = ["You are in area Temple of Knat (By Minex).", "Loriska   Temple Altar"]
                        else:
                            lines = ["Ok."]
                        for ln in lines:
                            is_p = ln.endswith("] >")
                            writer.write(
                                (
                                    json.dumps(
                                        {"type": "line", "raw_ansi": ln, "plain": ln, "is_prompt": is_p}
                                    )
                                    + "\n"
                                ).encode("utf-8")
                            )
                        if not any(ln.endswith("] >") for ln in lines):
                            p_ln = "[34/34hp 112/112m 100/100mv Room: <#1700> ] >"
                            writer.write(
                                (
                                    json.dumps(
                                        {"type": "line", "raw_ansi": p_ln, "plain": p_ln, "is_prompt": True}
                                    )
                                    + "\n"
                                ).encode("utf-8")
                            )
                        await writer.drain()

                try:
                    w1.write(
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
                    await w1.drain()
                    first_status = json.loads((await asyncio.wait_for(r1.readline(), timeout=1.5)).decode("utf-8"))
                    self.assertEqual(first_status.get("type"), "status")
                    self.assertTrue(brain.kill_switch_active)
                    self.assertEqual(brain.active_transport_mode(), "luasocket")

                    # While kill_switch_active=True, CommandGate MUST refuse sending
                    with self.assertRaises(FailedActionError):
                        await brain.gate.send("score", cooldown_key="op:blocked", respect_cooldown=False)
                    self.assertEqual(sent_cmds, [])

                    # Ping / pong heartbeat works cleanly
                    w1.write((json.dumps({"type": "control", "action": "ping"}) + "\n").encode("utf-8"))
                    await w1.drain()
                    pong_seen = False
                    for _ in range(5):
                        pkt = json.loads((await asyncio.wait_for(r1.readline(), timeout=1.5)).decode("utf-8"))
                        if pkt.get("action") == "pong":
                            pong_seen = True
                            break
                    self.assertTrue(pong_seen)

                    brain.db.update_character_vitals(prompt_verified=1)
                    brain.db.set_kv("crawl_completed", True)
                    brain.db.upsert_command_registry(
                        command_name="where", help_verified=True, help_keyword="WHERE"
                    )
                    pump_task = asyncio.create_task(mudlet_responder(r1, w1))

                    # Send #botstart so the real BotBrain -> _startup_sequence -> CommandGate -> Mudlet flow runs
                    w1.write((json.dumps({"type": "control", "action": "botstart"}) + "\n").encode("utf-8"))
                    await w1.drain()

                    try:
                        deadline = asyncio.get_running_loop().time() + 3.0
                        while asyncio.get_running_loop().time() < deadline:
                            st_now = brain.db.get_character_state()
                            if (
                                st_now.get("char_name") == "Loriska"
                                and st_now.get("room_key")
                                and brain.orchestrator.running
                            ):
                                break
                            await asyncio.sleep(0.02)
                        # Stop autonomous background loop and drain any in-flight reply before deterministic CommandGate checks
                        brain.orchestrator.stop("test_pause", kill_switch=False)
                        if brain.orchestrator._loop_task is not None and not brain.orchestrator._loop_task.done():
                            try:
                                await brain.orchestrator._loop_task
                            except asyncio.CancelledError:
                                pass
                        if brain._startup_task is not None and not brain._startup_task.done():
                            await asyncio.wait_for(brain._startup_task, timeout=1.5)
                        await asyncio.sleep(0.05)

                        st = brain.db.get_character_state()
                        self.assertEqual(st["char_name"], "Loriska")
                        self.assertEqual(st["class_name"], "Cleric")
                        self.assertEqual(st["level"], 3)
                        self.assertEqual(st["hp_cur"], 34)
                        self.assertEqual(st["hp_max"], 34)
                        self.assertEqual(st["resource_type"], "mana")
                        self.assertEqual(st["resource_cur"], 112)
                        self.assertEqual(st["mv_cur"], 100)
                        self.assertEqual(st["room_vnum"], 1700)
                        self.assertEqual(st["room_area"], "Temple of Knat")
                        self.assertIn("1700::Temple Altar", str(st["room_key"]))

                        # 4. CommandGate anti-repeat protection remains intact (4th identical command within 30s blocked)
                        await brain.gate.send("worth", cooldown_key="repeat_test", respect_cooldown=False)
                        await brain.gate.send("worth", cooldown_key="repeat_test", respect_cooldown=False)
                        await brain.gate.send("worth", cooldown_key="repeat_test", respect_cooldown=False)
                        with self.assertRaises(FailedActionError):
                            await brain.gate.send("worth", cooldown_key="repeat_test", respect_cooldown=False)

                        # 5. Spam warning over bridge engages 300s CommandGate lockout
                        w1.write(
                            (
                                json.dumps(
                                    {
                                        "type": "line",
                                        "raw_ansi": "You have entered the same command more than 20 consecutive times.",
                                        "plain": "You have entered the same command more than 20 consecutive times.",
                                        "is_prompt": False,
                                    }
                                )
                                + "\n"
                            ).encode("utf-8")
                        )
                        await w1.drain()
                        await asyncio.sleep(0.05)
                        with self.assertRaises(FailedActionError):
                            await brain.gate.send("score", cooldown_key="after_spam", respect_cooldown=False)
                    finally:
                        stop_pump.set()
                        await pump_task
                finally:
                    w1.close()
                    await w1.wait_closed()
                    await asyncio.sleep(0.05)

                # Disconnect engages kill_switch safely and allows clean reconnect
                self.assertTrue(brain.kill_switch_active)
                self.assertEqual(brain.active_transport_mode(), "none")

                r2, w2 = await asyncio.open_connection("127.0.0.1", port)
                try:
                    w2.write(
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
                    await w2.drain()
                    re_status = json.loads((await asyncio.wait_for(r2.readline(), timeout=1.5)).decode("utf-8"))
                    self.assertEqual(re_status.get("type"), "status")
                    self.assertEqual(brain.active_transport_mode(), "luasocket")
                finally:
                    w2.close()
                    await w2.wait_closed()
                    await asyncio.sleep(0.05)
            finally:
                server.close()
                await server.wait_closed()
                await brain.shutdown()
                brain.db.close()

        asyncio.run(scenario())

        # Ensure bridge token never entered SQLite tables
        con = sqlite3.connect(cfg.db_path)
        try:
            for tbl in ("raw_logs", "command_log", "unknown_lines", "perf_metrics"):
                joined = json.dumps(con.execute(f"SELECT * FROM {tbl}").fetchall())
                self.assertNotIn(bridge_tok, joined, f"Bridge token leaked in {tbl}")
        finally:
            con.close()


if __name__ == "__main__":
    unittest.main()
