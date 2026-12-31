"""Isolated unit & integration tests for autonomous verification, security,
launcher preflight/DB snapshot/process ownership, and sanitized reporting.
"""

from __future__ import annotations

import asyncio
import json
import os
import socket
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any
from urllib import error as urllib_error
from urllib import request

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from dod_bot_pkg.brain import BotBrain
from dod_bot_pkg.config import BotConfig
from dod_bot_pkg.db import BotDatabase
from dod_bot_pkg.verify_launcher import (
    PID_FILENAME,
    launch_autonomous_verification,
    run_preflight_checks,
    stop_launched_verification,
)


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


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
        with request.urlopen(req, timeout=5.0) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, json.loads(raw)
    except urllib_error.HTTPError as exc:
        raw = exc.read().decode("utf-8")
        return exc.code, json.loads(raw)


class _SimMudletLuaSocketClient:
    """Async TCP Mudlet simulator that responds to CommandGate commands over LuaSocket."""

    def __init__(self, port: int, token: str = "") -> None:
        self.port = port
        self.token = token
        self.reader: asyncio.StreamReader | None = None
        self.writer: asyncio.StreamWriter | None = None
        self._task: asyncio.Task[None] | None = None
        self.enabled = False
        self.verify_mode = False
        self.kill_switch = False
        self.commands_received: list[str] = []
        self.outbound_controls: list[dict[str, Any]] = []
        self.suppress_command_replies = False
        self.corrupt_score_reply = False

        # Simulated character & world state
        self.room_vnum = 3001
        self.hp = 120
        self.hp_max = 120
        self.mana = 100
        self.mana_max = 100
        self.mv = 100
        self.mv_max = 100
        self.position = "standing"
        self.in_combat = False
        self.combat_round = 0

    async def connect(self) -> None:
        self.reader, self.writer = await asyncio.open_connection("127.0.0.1", self.port)
        hello = {
            "type": "hello",
            "transport": "luasocket",
            "client": "Mudlet Sim",
            "bridge_version": "2.1",
            "supports_verify_mode": True,
            "enabled": False,
            "verify_mode": False,
            "kill_switch": False,
            "existing_mudlet_rooms": {},
        }
        if self.token:
            hello["token"] = self.token
        await self._send_pkt(hello)
        # Simulate Mudlet initial idle handshake packet (not explicit #botstop)
        await self._send_pkt(
            {
                "type": "control",
                "action": "botstop",
                "explicit_stop": False,
                "reason": "Waiting for #botstart",
            }
        )
        # Emit initial logged-in prompt so LoginFSM sees character logged in
        await self._emit_prompt()
        self._task = asyncio.create_task(self._rx_loop())

    async def close(self) -> None:
        if self._task is not None and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        if self.writer is not None:
            self.writer.close()
            try:
                await self.writer.wait_closed()
            except Exception:
                pass

    async def _send_pkt(self, pkt: dict[str, Any]) -> None:
        assert self.writer is not None
        self.writer.write((json.dumps(pkt) + "\n").encode("utf-8"))
        await self.writer.drain()

    async def emit_line(self, text: str, *, is_prompt: bool = False) -> None:
        await self._send_pkt(
            {
                "type": "line",
                "raw_ansi": text,
                "plain": text,
                "is_prompt": is_prompt,
                "is_pager": False,
            }
        )

    async def _emit_prompt(self) -> None:
        if self.in_combat:
            line = f"<{self.hp}/{self.hp_max}hp {self.mana}/{self.mana_max}m {self.mv}mv 2500/5000 +250 >[dusk]"
        else:
            line = (
                f"[{self.hp}/{self.hp_max}hp {self.mana}/{self.mana_max}m "
                f"{self.mv}/{self.mv_max}mv Room: <#{self.room_vnum}> ] >"
            )
        await self.emit_line(line, is_prompt=True)

    async def _rx_loop(self) -> None:
        assert self.reader is not None
        while True:
            raw = await self.reader.readline()
            if not raw:
                break
            try:
                msg = json.loads(raw.decode("utf-8", errors="replace").strip())
            except json.JSONDecodeError:
                continue
            if not isinstance(msg, dict):
                continue
            action = msg.get("action")
            if action:
                self.outbound_controls.append(msg)
            if action == "ping":
                await self._send_pkt({"type": "control", "action": "pong"})
            elif action == "verify_mode":
                if not self.kill_switch:
                    self.verify_mode = bool(msg.get("active", False))
            elif action == "halt":
                self.enabled = False
                self.verify_mode = False
                self.kill_switch = True
            elif isinstance(msg.get("cmd"), str):
                cmd = msg["cmd"]
                if (not self.enabled and not self.verify_mode) or self.kill_switch:
                    continue
                self.commands_received.append(cmd)
                if self.suppress_command_replies:
                    continue
                await self._respond_to_mud_cmd(cmd)

    async def _respond_to_mud_cmd(self, cmd: str) -> None:
        low = cmd.strip().lower()
        if low in ("", "\n"):
            await self._emit_prompt()
            return
        if low == "score":
            if self.corrupt_score_reply:
                await self.emit_line("Garbled output without score headers.")
                await self._emit_prompt()
                return
            lines = [
                "Score for TestVerifyChar, Level 5 Warrior.",
                "Race: Human     Class: Warrior   Age: 18   Played: 2 hours",
                f"HitPoints: {self.hp}/{self.hp_max}   Mana: {self.mana}/{self.mana_max}   Move: {self.mv}/{self.mv_max}",
                "STR: 16(16)  INT: 12(12)  WIS: 12(12)  DEX: 15(15)  CON: 14(14)  CHA: 11(11)  LCK: 13(13)",
                "Gold: 150    Exp: 2500/5000    Align: +250 (Good)",
                "You are well rested.",
                "You are hungry.",
                "You are thirsty.",
                "Mental state: You are completely relaxed and clear-headed.",
                f"Position: You are {self.position}.",
            ]
            for l in lines:
                await self.emit_line(l)
            await self._emit_prompt()
            return
        if low == "equipment":
            for l in [
                "You are using:",
                "<used as light>     (Glowing) a glowing lantern",
                "<wielded>           an iron short sword",
            ]:
                await self.emit_line(l)
            await self._emit_prompt()
            return
        if low == "inventory":
            for l in [
                "You are carrying:",
                "     ( 2) a healing potion",
                "     ( 1) a crusty loaf of bread",
                "     ( 1) a brass lantern",
            ]:
                await self.emit_line(l)
            await self._emit_prompt()
            return
        if low == "look":
            if self.room_vnum == 3001:
                lines = [
                    "Dirt Alleyway",
                    "A quiet dirt alley runs north past small wooden crates.",
                    "Exits: north south",
                    "A little rat stands here.",
                ]
            else:
                lines = [
                    "North Cobble Path",
                    "A cobblestone path leads back south into the alley.",
                    "Exits: south",
                ]
            for l in lines:
                await self.emit_line(l)
            await self._emit_prompt()
            return
        if low == "where":
            await self.emit_line("You are in area Outskirts.")
            await self.emit_line(
                "TestVerifyChar   Dirt Alleyway" if self.room_vnum == 3001 else "TestVerifyChar   North Cobble Path"
            )
            await self._emit_prompt()
            return
        if low == "quests":
            await self.emit_line("You are not currently on a quest.")
            await self._emit_prompt()
            return
        if low == "affected":
            await self.emit_line("You are affected by the following:")
            await self.emit_line("Spell: 'armor' modifies armor class by -20 for 12 hours.")
            await self._emit_prompt()
            return
        if low == "practice":
            await self.emit_line("--------------------------------[ Skills ]---------------------------------")
            await self.emit_line("slash                      75%   enhanced damage            40%")
            await self.emit_line("You have 4 practice sessions left.")
            await self._emit_prompt()
            return
        if low.startswith("help"):
            await self.emit_line("Warrior - Masters of melee combat and armor.")
            await self._emit_prompt()
            return
        if low == "stand":
            self.position = "standing"
            await self.emit_line("You stand up.")
            await self._emit_prompt()
            return
        if low == "rest":
            self.position = "resting"
            await self.emit_line("You sit down and rest your tired bones.")
            await self._emit_prompt()
            return
        if low in ("north", "n"):
            if self.room_vnum == 3001:
                self.room_vnum = 3002
                await self.emit_line("North Cobble Path")
                await self.emit_line("A cobblestone path leads back south into the alley.")
                await self.emit_line("Exits: south")
            else:
                await self.emit_line("Alas, you cannot go that way.")
            await self._emit_prompt()
            return
        if low in ("south", "s"):
            if self.room_vnum == 3002:
                self.room_vnum = 3001
                await self.emit_line("Dirt Alleyway")
                await self.emit_line("A quiet dirt alley runs north past small wooden crates.")
                await self.emit_line("Exits: north south")
                await self.emit_line("A little rat stands here.")
            else:
                await self.emit_line("Alas, you cannot go that way.")
            await self._emit_prompt()
            return
        if low in ("east", "west", "up", "down", "ne", "nw", "se", "sw", "northeast", "northwest", "southeast", "southwest"):
            await self.emit_line("Alas, you cannot go that way.")
            await self._emit_prompt()
            return
        if low.startswith("consider "):
            await self.emit_line("The little rat looks like an easy kill!")
            await self._emit_prompt()
            return
        if low.startswith("kill "):
            self.in_combat = True
            self.combat_round += 1
            self.hp = max(112, self.hp - 3)
            await self.emit_line("Your slash wounds a little rat.")
            await self.emit_line("A little rat's bite scratches you.")
            await self.emit_line("Your slash MUTILATES a little rat!")
            await self.emit_line("A little rat is DEAD!!")
            await self.emit_line("You gain 45 experience points.")
            self.in_combat = False
            await self._emit_prompt()
            return
        if low == "flee":
            self.in_combat = False
            await self.emit_line("You flee head over heels!")
            await self._emit_prompt()
            return
        await self.emit_line("Huh?")
        await self._emit_prompt()


class TestAutonomousVerification(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _make_brain(
        self,
        *,
        bridge_token: str = "",
        name: str = "test.db",
    ) -> BotBrain:
        cfg = BotConfig(
            db_path=str(self.tmp_path / name),
            profiles_path=str(self.tmp_path / "missing_profiles.json"),
            live_log_path=str(self.tmp_path / "live.log"),
            bridge_token=bridge_token,
            non_combat_min_delay=0.0,
            non_combat_max_delay=0.0,
            combat_delay=0.0,
        )
        return BotBrain(cfg)

    def test_offline_ledger_honesty_resume_force_and_dangerous_tier_blocked(self) -> None:
        brain = self._make_brain()

        async def scenario() -> None:
            rep_dir = self.tmp_path / "reports"
            res1 = await brain.verifier.run_verification_suite(
                resume=True,
                force=False,
                report_dir=rep_dir,
            )
            self.assertEqual(res1["status"], "completed")
            self.assertFalse(brain.orchestrator.running)
            self.assertTrue(brain.kill_switch_active)

            # Check DB ledger invariants
            ledger = {e["test_id"]: e for e in brain.db.get_verification_ledger()}
            self.assertEqual(ledger["bridge.transport_health"]["status"], "BLOCKED")
            self.assertEqual(ledger["persistence.sqlite_wal_integrity"]["status"], "PASS")
            self.assertIn(ledger["knowledge.cartobot_provenance_audit"]["status"], ("PASS", "PARTIAL"))
            # Dangerous test NEVER auto-executes
            self.assertEqual(ledger["safety.dangerous_operations_guard"]["status"], "BLOCKED")
            # Live MUD tests MUST record BLOCKED when Mudlet isn't connected — never PASS!
            self.assertEqual(ledger["perception.score_stats"]["status"], "BLOCKED")
            self.assertEqual(ledger["combat.controlled_live_observation"]["status"], "BLOCKED")
            self.assertEqual(res1["skipped_resumed"], 0)

            # Seed one previously-passed non-recheck test to verify resume skips PASS tests & force re-runs all
            brain.db.upsert_verification_result(
                test_id="perception.score_stats",
                suite="perception",
                title="Live score command, stats, mental state & currency parsing",
                risk_level="read_only",
                execution_mode="live_mud",
                status="PASS",
                run_id="prior_seed_run",
                confidence=1.0,
                evidence_summary="Prior live verification pass",
            )
            res2 = await brain.verifier.run_verification_suite(
                resume=True,
                force=False,
                report_dir=rep_dir,
            )
            self.assertEqual(res2["skipped_resumed"], 1)

            # Force run re-executes everything (0 skipped)
            res3 = await brain.verifier.run_verification_suite(
                resume=True,
                force=True,
                report_dir=rep_dir,
            )
            self.assertEqual(res3["skipped_resumed"], 0)

        try:
            asyncio.run(scenario())
        finally:
            brain.db.close()

    def test_evidence_gating_prevents_false_pass_on_empty_or_corrupt_replies(self) -> None:
        brain = self._make_brain()

        async def scenario() -> None:
            server = await asyncio.start_server(brain.handle_client, "127.0.0.1", 0)
            port = server.sockets[0].getsockname()[1]
            sim = _SimMudletLuaSocketClient(port)
            try:
                await sim.connect()
                await asyncio.sleep(0.08)
                self.assertTrue(brain.login.is_logged_in)
                # Suppress replies to simulate unloaded Lua / dropped sends
                sim.suppress_command_replies = True
                brain.gate.capture_timeout_sec = 0.25
                res = await brain.verifier.run_verification_suite(
                    resume=False,
                    force=True,
                    allow_state_changing=False,
                    allow_combat=False,
                    max_duration_sec=20.0,
                    report_dir=self.tmp_path / "reports",
                )
                ledger = {e["test_id"]: e for e in brain.db.get_verification_ledger()}
                self.assertIn(ledger["bridge.command_correlation"]["status"], ("FAIL", "BLOCKED"))
                self.assertNotEqual(ledger["perception.score_stats"]["status"], "PASS")
                self.assertTrue(Path(res["report_path"]).exists())
            finally:
                await sim.close()
                server.close()
                await server.wait_closed()

        try:
            asyncio.run(scenario())
        finally:
            brain.db.close()

    def test_combat_and_navigation_safety_guards_enforce_strict_preconditions(self) -> None:
        brain = self._make_brain()

        async def scenario() -> None:
            # 1. Combat blocked if allow_combat is False
            spec_combat = next(
                s for s in __import__("dod_bot_pkg.verification", fromlist=["REGISTERED_TESTS"]).REGISTERED_TESTS
                if s.test_id == "combat.controlled_live_observation"
            )
            res_disabled = await brain.verifier._test_combat_controlled_live(
                spec_combat, {"allow_combat": False}
            )
            self.assertEqual(res_disabled["status"], "BLOCKED")

            # 2. Combat blocked if HP < 90%
            brain.db.update_character_vitals(hp_cur=45, hp_max=100, mv_cur=100, mv_max=100, position="standing")
            res_low_hp = await brain.verifier._test_combat_controlled_live(
                spec_combat, {"allow_combat": True}
            )
            self.assertEqual(res_low_hp["status"], "BLOCKED")
            self.assertIn("hp>=90%", str(res_low_hp.get("missing_requirement")))

            # 3. Combat blocked in no_combat room
            rk_safe = brain.db.upsert_room(3001, "Recall Altar", "Midgaard")
            brain.db.update_character_vitals(
                hp_cur=100,
                hp_max=100,
                mv_cur=100,
                mv_max=100,
                resource_cur=100,
                resource_max=100,
                room_key=rk_safe,
            )
            brain.db.set_kv("no_combat_rooms", {rk_safe: {"title": "Recall Altar"}})
            res_safe_room = await brain.verifier._test_combat_controlled_live(
                spec_combat, {"allow_combat": True}
            )
            self.assertEqual(res_safe_room["status"], "BLOCKED")
            self.assertIn("no_combat", str(res_safe_room.get("missing_requirement")))

        try:
            asyncio.run(scenario())
        finally:
            brain.db.close()

    def test_targeted_verification_selection_and_invalid_ids(self) -> None:
        brain = self._make_brain()

        async def scenario() -> None:
            invalid = brain.verifier.start_run(test_ids=["not.a.registered.test"])
            self.assertTrue(invalid["blocked"])
            self.assertEqual(invalid["reason"], "unknown_test_ids:not.a.registered.test")
            empty = brain.verifier.start_run(test_ids=[])
            self.assertTrue(empty["blocked"])
            self.assertEqual(empty["reason"], "test_ids_must_not_be_empty")

            result = await brain.verifier.run_verification_suite(
                resume=False,
                force=True,
                allow_state_changing=False,
                allow_combat=False,
                test_ids=["perception.score_stats"],
                report_dir=self.tmp_path / "targeted_reports",
            )
            self.assertEqual(result["status"], "completed")
            self.assertEqual(result["executed_count"], 1)
            self.assertEqual(result["selected_test_ids"], ["perception.score_stats"])

            run_entries = [
                row for row in brain.db.get_verification_ledger()
                if row.get("last_run_id") == result["run_id"]
            ]
            self.assertEqual([row["test_id"] for row in run_entries], ["perception.score_stats"])
            # With no Mudlet connection, the live test must be BLOCKED, never falsely PASS.
            self.assertEqual(run_entries[0]["status"], "BLOCKED")
            report_text = Path(result["report_path"]).read_text(encoding="utf-8")
            self.assertIn("Selected Test Scope : perception.score_stats", report_text)
            self.assertNotIn("combat.controlled_live_observation", report_text)

        try:
            asyncio.run(scenario())
        finally:
            brain.db.close()

    def test_verify_http_auth_nonloopback_guard_and_no_shell_endpoints(self) -> None:
        token = "TopSecretVerifyTok_9911"
        brain = self._make_brain(bridge_token=token)
        brain._bridge_host = "0.0.0.0"
        brain._bridge_token = ""
        with self.assertRaises(RuntimeError):
            asyncio.run(brain.run())

        brain._bridge_host = "127.0.0.1"
        brain._bridge_token = token

        async def scenario() -> None:
            server = await asyncio.start_server(brain.handle_client, "127.0.0.1", 0)
            port = server.sockets[0].getsockname()[1]
            try:
                for method, path, body in (
                    ("GET", "/bridge/verify/status", None),
                    ("POST", "/bridge/verify/start", {}),
                    ("POST", "/bridge/verify/stop", {}),
                    ("GET", "/bridge/verify/report", None),
                ):
                    st, _ = await asyncio.to_thread(_http_call, port, method, path, body)
                    self.assertEqual(st, 401)

                st_ok, data_ok = await asyncio.to_thread(
                    _http_call,
                    port,
                    "GET",
                    "/bridge/verify/status",
                    headers={"X-Bridge-Token": token},
                )
                self.assertEqual(st_ok, 200)
                self.assertTrue(data_ok["ok"])
                self.assertFalse(data_ok["running"])

                st_404, _ = await asyncio.to_thread(
                    _http_call,
                    port,
                    "POST",
                    "/bridge/verify/exec",
                    {"cmd": "whoami"},
                    headers={"X-Bridge-Token": token},
                )
                self.assertEqual(st_404, 404)
            finally:
                server.close()
                await server.wait_closed()

        try:
            asyncio.run(scenario())
        finally:
            brain.db.close()

    def test_end_to_end_live_mud_verification_and_report_sanitization(self) -> None:
        token = "VerifyLiveSecret_XYZ88"
        brain = self._make_brain(bridge_token=token)
        brain.gate.capture_timeout_sec = 0.5
        # Pre-seed safe bidirectional mapped exits & an identified healing potion so navigation & safe combat readiness pass
        rk1 = brain.db.upsert_room(3001, "Dirt Alleyway", "Outskirts")
        rk2 = brain.db.upsert_room(3002, "North Cobble Path", "Outskirts")
        brain.db.upsert_room_exit(rk1, "north", to_room_key=rk2, verified=True)
        brain.db.upsert_room_exit(rk2, "south", to_room_key=rk1, verified=True)
        brain.db.upsert_consumable(
            item_key="a healing potion",
            item_name="a healing potion",
            keyword="potion",
            item_type="potion",
            role="healing",
            effects=["heal"],
            count=2,
            identified=True,
        )

        async def scenario() -> None:
            server = await asyncio.start_server(brain.handle_client, "127.0.0.1", 0)
            port = server.sockets[0].getsockname()[1]
            sim = _SimMudletLuaSocketClient(port, token=token)
            try:
                await sim.connect()
                # Emit secret & non-loopback IP through Mudlet inbound stream to prove BotBrain scrubs before raw_logs
                await sim.emit_line(
                    f"Whisper DOD_BRIDGE_TOKEN={token} from 203.0.113.55",
                    is_prompt=False,
                )
                await asyncio.sleep(0.08)

                # Confirm initial idle handshake did NOT trip user_botstop lock
                self.assertFalse(brain._user_botstop_tripped)
                self.assertTrue(brain.is_transport_connected())

                # Trigger autonomous verification via scoped HTTP endpoint
                st_start, start_resp = await asyncio.to_thread(
                    _http_call,
                    port,
                    "POST",
                    "/bridge/verify/start",
                    {"resume": True, "force": True, "max_duration_sec": 30.0},
                    headers={"X-Bridge-Token": token},
                )
                self.assertEqual(st_start, 200)
                self.assertTrue(start_resp["ok"])

                # Wait until completion while BotOrchestrator MUST stay stopped
                st_now: dict[str, Any] = {}
                for _ in range(300):
                    self.assertFalse(brain.orchestrator.running)
                    _, st_now = await asyncio.to_thread(
                        _http_call,
                        port,
                        "GET",
                        "/bridge/verify/status",
                        headers={"X-Bridge-Token": token},
                    )
                    if not st_now.get("running"):
                        break
                    await asyncio.sleep(0.05)

                self.assertFalse(st_now.get("running"), msg=f"Verification did not finish in time: {st_now}")
                self.assertFalse(brain.orchestrator.running)
                self.assertTrue(brain.kill_switch_active)

                # Verify Mudlet received verify_mode=True then verify_mode=False
                vm_events = [
                    c for c in sim.outbound_controls if c.get("action") == "verify_mode"
                ]
                self.assertGreaterEqual(len(vm_events), 2)
                self.assertTrue(vm_events[0].get("active"))
                self.assertFalse(vm_events[-1].get("active"))

                # Verify CommandGate dispatched live verification commands
                self.assertIn("score", sim.commands_received)
                self.assertIn("equipment", sim.commands_received)
                self.assertIn("inventory", sim.commands_received)
                self.assertIn("look", sim.commands_received)

                # Inspect ledger results for real evidence-backed PASS
                ledger = {e["test_id"]: e for e in brain.db.get_verification_ledger()}
                self.assertEqual(ledger["bridge.command_correlation"]["status"], "PASS")
                self.assertEqual(ledger["perception.score_stats"]["status"], "PASS")
                self.assertEqual(ledger["perception.equipment"]["status"], "PASS")
                self.assertEqual(ledger["perception.inventory"]["status"], "PASS")
                self.assertEqual(ledger["perception.room_and_exits"]["status"], "PASS")
                self.assertEqual(ledger["navigation.safe_step_and_return"]["status"], "PASS")
                self.assertEqual(ledger["combat.controlled_live_observation"]["status"], "PASS")
                self.assertEqual(ledger["capabilities.quests_and_clerks"]["status"], "PASS")
                self.assertEqual(ledger["persistence.raw_log_and_command_log"]["status"], "PASS")
                self.assertEqual(ledger["safety.dangerous_operations_guard"]["status"], "BLOCKED")

                # Report retrieval & strict sanitization check
                _, rep = await asyncio.to_thread(
                    _http_call,
                    port,
                    "GET",
                    "/bridge/verify/report",
                    headers={"X-Bridge-Token": token},
                )
                rep_text = str(rep["report_text"])
                self.assertNotIn(token, rep_text)
                self.assertNotIn("203.0.113.55", rep_text)
                self.assertIn("mode=live_mud", rep_text)
                self.assertIn("mode=bridge_local", rep_text)
                self.assertTrue(Path(rep["report_path"]).exists())
            finally:
                await sim.close()
                server.close()
                await server.wait_closed()
                await brain.shutdown()

        try:
            asyncio.run(scenario())
        finally:
            brain.db.close()

    def test_explicit_botstop_aborts_verification_immediately(self) -> None:
        brain = self._make_brain()

        async def scenario() -> None:
            server = await asyncio.start_server(brain.handle_client, "127.0.0.1", 0)
            port = server.sockets[0].getsockname()[1]
            sim = _SimMudletLuaSocketClient(port)
            try:
                await sim.connect()
                await asyncio.sleep(0.05)
                # Trip explicit #botstop
                sim.kill_switch = True
                await sim._send_pkt(
                    {
                        "type": "control",
                        "action": "botstop",
                        "explicit_stop": True,
                        "reason": "#botstop",
                    }
                )
                await asyncio.sleep(0.05)
                self.assertTrue(brain._user_botstop_tripped)
                start_res = brain.verifier.start_run(resume=True)
                self.assertTrue(start_res["blocked"])
                self.assertEqual(start_res["reason"], "user_botstop_tripped")
            finally:
                await sim.close()
                server.close()
                await server.wait_closed()

        try:
            asyncio.run(scenario())
        finally:
            brain.db.close()

    def test_launcher_preflight_backup_duplicate_prevention_and_safe_stop(self) -> None:
        # Prepare isolated workspace with .env + pre-existing dod_master.db
        free_port = _find_free_port()
        tok = "LauncherTestSecret_4242"
        (self.tmp_path / ".env").write_text(
            f"DOD_BRIDGE_HOST=127.0.0.1\nDOD_BRIDGE_PORT={free_port}\nDOD_BRIDGE_TOKEN={tok}\n",
            encoding="utf-8",
        )
        db = BotDatabase(self.tmp_path / "dod_master.db")
        db.update_character_vitals(char_name="SnapshotHero", level=4, hp_cur=50, hp_max=50)
        db.close()

        # 1. Pre-flight check creates non-destructive backup
        pre = run_preflight_checks(self.tmp_path)
        self.assertTrue(pre["ok"])
        self.assertEqual(pre["port"], free_port)
        self.assertTrue(pre["auth_configured"])
        self.assertIsNotNone(pre["backup_path"])
        bk_conn = sqlite3.connect(pre["backup_path"])
        try:
            row = bk_conn.execute("SELECT char_name FROM character_state WHERE id = 1").fetchone()
            self.assertEqual(row[0], "SnapshotHero")
        finally:
            bk_conn.close()

        # 2. Safe stop must NEVER terminate an unrelated process whose PID happens to be in PID file
        unrelated = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(10)"])
        try:
            (self.tmp_path / PID_FILENAME).write_text(
                json.dumps({"pid": unrelated.pid, "port": free_port}),
                encoding="utf-8",
            )
            rc_stop = stop_launched_verification(self.tmp_path, port_override=free_port)
            self.assertNotEqual(rc_stop, 0)
            self.assertIsNone(unrelated.poll())
        finally:
            (self.tmp_path / PID_FILENAME).unlink(missing_ok=True)
            unrelated.terminate()
            unrelated.wait(timeout=3)

        # 3. Real end-to-end launcher run spawning BotBrain on localhost ephemeral port
        repo_root = Path(__file__).resolve().parent.parent
        # Copy dod_bot_pkg pointer via PYTHONPATH during test subprocess
        env_orig = os.environ.get("PYTHONPATH", "")
        os.environ["PYTHONPATH"] = f"{repo_root}{os.pathsep}{env_orig}" if env_orig else str(repo_root)
        try:
            # 3a. Launcher starts BotBrain, runs local checks + report, and shuts it down cleanly
            res = launch_autonomous_verification(
                self.tmp_path,
                port_override=free_port,
                wait_mudlet_sec=0.0,
                enable_ngrok=True,  # token is configured; ngrok likely absent -> degrades cleanly without crash
                keep_brain_running=False,
            )
            self.assertTrue(res["ok"], msg=f"Launcher failed: {res}")
            self.assertTrue(Path(res["report_path"]).exists())
            self.assertTrue(Path(res["latest_report_path"]).exists())
            self.assertNotIn(tok, res["report_text"])
            self.assertFalse((self.tmp_path / PID_FILENAME).exists())

            # 3b. Duplicate BotBrain prevention + --stop safe shutdown of owned BotBrain
            existing_proc = subprocess.Popen(
                [sys.executable, "-m", "dod_bot_pkg.brain", "--host", "127.0.0.1", "--port", str(free_port)],
                cwd=str(self.tmp_path),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            try:
                (self.tmp_path / PID_FILENAME).write_text(
                    json.dumps({"pid": existing_proc.pid, "host": "127.0.0.1", "port": free_port}),
                    encoding="utf-8",
                )
                import time as _t
                for _ in range(40):
                    try:
                        st_h, _ = _http_call(free_port, "GET", "/bridge/health")
                        if st_h == 200:
                            break
                    except Exception:
                        _t.sleep(0.1)
                res_reuse = launch_autonomous_verification(
                    self.tmp_path,
                    port_override=free_port,
                    wait_mudlet_sec=0.0,
                    keep_brain_running=True,
                )
                self.assertTrue(res_reuse["ok"])
                self.assertIsNone(existing_proc.poll())

                rc_owned_stop = stop_launched_verification(self.tmp_path, port_override=free_port)
                self.assertEqual(rc_owned_stop, 0)
                existing_proc.wait(timeout=5)
                self.assertFalse((self.tmp_path / PID_FILENAME).exists())
            finally:
                if existing_proc.poll() is None:
                    existing_proc.terminate()
                    existing_proc.wait(timeout=3)
        finally:
            (self.tmp_path / PID_FILENAME).unlink(missing_ok=True)
            if env_orig:
                os.environ["PYTHONPATH"] = env_orig
            else:
                os.environ.pop("PYTHONPATH", None)

        # 4. Refusal of ngrok without auth token
        (self.tmp_path / ".env").write_text(
            f"DOD_BRIDGE_HOST=127.0.0.1\nDOD_BRIDGE_PORT={free_port}\n",
            encoding="utf-8",
        )
        from dod_bot_pkg.verify_launcher import _maybe_start_ngrok

        proc_ng, ng_info = _maybe_start_ngrok(free_port, auth_configured=False)
        self.assertIsNone(proc_ng)
        self.assertFalse(ng_info["active"])
        self.assertEqual(ng_info["reason"], "refused_ngrok_without_DOD_BRIDGE_TOKEN")


if __name__ == "__main__":
    unittest.main()
