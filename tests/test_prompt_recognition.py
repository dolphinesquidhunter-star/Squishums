"""Tests for PART 1: Prompt Recognition Fix, Unrecognised Prompt Handling, and Timeout Circuit Breaker."""

from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from dod_bot_pkg.brain import BotBrain
from dod_bot_pkg.command_gate import FailedActionError
from dod_bot_pkg.config import BotConfig
from dod_bot_pkg.parser import StreamParser, looks_like_prompt

BRIDGE_LUA = Path(__file__).resolve().parent.parent / "mudlet" / "dod_bot_bridge.lua"


class TestPromptRecognitionAndTimeouts(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = str(Path(self.tmp.name) / "prompt_test.db")
        self.cfg = BotConfig(
            db_path=self.db_path,
            profiles_path=str(Path(self.tmp.name) / "missing_profiles.json"),
            non_combat_min_delay=0.0,
            non_combat_max_delay=0.0,
        )
        self.brain = BotBrain(self.cfg)
        self.brain._http_session_active = True
        self.brain._http_heartbeat_seen = True
        self.brain._http_last_seen = self.brain._clock()
        self.brain._http_session_id = "test-http-1"
        self.brain.kill_switch_active = False

    def tearDown(self) -> None:
        self.brain.db.close()
        self.tmp.cleanup()

    def test_exact_mana_prompt_parses_and_ends_capture(self) -> None:
        sp = StreamParser()
        evts = sp.feed_line("[26/26hp 120/120Mana 110/110mv Room: <#1730> ] >")
        self.assertEqual(len(evts), 1)
        self.assertEqual(evts[0].data["resource_type"], "mana")
        self.assertEqual(evts[0].data["room_vnum"], 1730)

        async def scenario() -> None:
            task = asyncio.create_task(self.brain.gate.send("look"))
            await asyncio.sleep(0.02)
            self.brain.on_incoming_line("Temple Square", "Temple Square", False)
            self.brain.on_incoming_line(
                "[26/26hp 120/120Mana 110/110mv Room: <#1730> ] >",
                "[26/26hp 120/120Mana 110/110mv Room: <#1730> ] >",
                False,
            )
            res = await asyncio.wait_for(task, timeout=1.0)
            self.assertEqual(res.outcome, "ok")
            self.assertEqual(res.lines, ["Temple Square"])
            st = self.brain.db.get_character_state()
            self.assertEqual(st["resource_type"], "mana")
            self.assertEqual(self.brain.last_recognised_prompt, "[26/26hp 120/120Mana 110/110mv Room: <#1730> ] >")

        asyncio.run(scenario())

    def test_unrecognised_prompt_like_line_ends_capture_logs_once_and_alerts_panel(self) -> None:
        weird_prompt = "<26hp | 120Mana | 110mv | Zone: Foo>"
        self.assertTrue(looks_like_prompt(weird_prompt))

        async def scenario() -> None:
            task = asyncio.create_task(self.brain.gate.send("look"))
            await asyncio.sleep(0.02)
            self.brain.on_incoming_line("A quiet room", "A quiet room", False)
            self.brain.on_incoming_line(weird_prompt, weird_prompt, False)
            res = await asyncio.wait_for(task, timeout=0.5)
            self.assertEqual(res.outcome, "ok")
            self.assertEqual(res.lines, ["A quiet room"])

            # Sending the same unrecognised prompt again must NOT duplicate unknown_lines row
            self.brain.on_incoming_line(weird_prompt, weird_prompt, False)
            await asyncio.sleep(0.02)

            rows = self.brain.db.conn.execute(
                "SELECT plain_text, context_mode FROM unknown_lines WHERE plain_text = ?",
                (weird_prompt,),
            ).fetchall()
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["context_mode"], "unrecognised_prompt")

            status = self.brain.orchestrator.build_status_payload()
            self.assertEqual(status["alert"], "PROMPT FORMAT NOT RECOGNISED")
            self.assertEqual(status["banner"], "PROMPT FORMAT NOT RECOGNISED")

        asyncio.run(scenario())

    def test_post_line_idle_ends_capture_without_prompt_after_1_5s_budget(self) -> None:
        self.assertEqual(self.brain.capture_idle_timeout, 8.0)
        self.assertEqual(self.brain.capture_post_line_idle_timeout, 1.5)

        async def scenario() -> None:
            self.brain.capture_idle_timeout = 5.0
            self.brain.capture_post_line_idle_timeout = 0.08
            with self.assertNoLogs("dod_brain", level="WARNING"):
                task = asyncio.create_task(self.brain.gate.send("who"))
                await asyncio.sleep(0.02)
                self.brain.on_incoming_line("Players online: 1", "Players online: 1", False)
                res = await asyncio.wait_for(task, timeout=0.8)
            self.assertEqual(res.outcome, "ok")
            self.assertEqual(res.lines, ["Players online: 1"])
            self.assertEqual(self.brain.capture_timeout_count, 0)
            self.assertEqual(self.brain.consecutive_capture_timeouts, 0)

        asyncio.run(scenario())

    def test_three_consecutive_timeouts_pause_all_and_block_crawl(self) -> None:
        async def scenario() -> None:
            self.brain.capture_idle_timeout = 0.04
            self.brain.capture_post_line_idle_timeout = 0.04
            self.brain.orchestrator.start("#botstart")
            self.assertTrue(self.brain.orchestrator.running)

            for idx in range(3):
                await self.brain.gate.send(f"look_{idx}", cooldown_key=f"t:{idx}")

            self.assertEqual(self.brain.capture_timeout_count, 3)
            self.assertEqual(self.brain.consecutive_capture_timeouts, 3)
            self.assertTrue(self.brain.kill_switch_active)
            self.assertFalse(self.brain.orchestrator.running)
            self.assertTrue(self.brain.crawler.paused)

            status = self.brain.orchestrator.build_status_payload()
            self.assertEqual(status["alert"], "NO GAME RESPONSES: check prompt or connection")
            self.assertEqual(status["banner"], "NO GAME RESPONSES: check prompt or connection")

            # Crawler must refuse to run while captures are failing / paused
            sent_before = len(self.brain._http_outbound_queue)
            await self.brain.crawler.run_essential_crawl()
            with self.assertRaises(FailedActionError):
                await self.brain.gate.send("north")
            # No new cmd packets sent while stopped
            cmds_after = [
                p for p in self.brain._http_outbound_queue[sent_before:] if "cmd" in p
            ]
            self.assertEqual(cmds_after, [])

            # Pressing START clears pause, timeout counter, and alert
            await self.brain._handle_bridge_message({"type": "control", "action": "botstart"})
            self.assertFalse(self.brain.kill_switch_active)
            self.assertEqual(self.brain.consecutive_capture_timeouts, 0)
            self.assertFalse(self.brain.crawler.paused)
            self.assertEqual(self.brain.orchestrator.build_status_payload()["alert"], "")
            self.brain.engage_botstop("test_done")

        asyncio.run(scenario())

    def test_mudlet_bridge_supports_mana_and_botdiag_fields(self) -> None:
        lua_src = BRIDGE_LUA.read_text(encoding="utf-8")
        self.assertIn("recentRawLines", lua_src)
        self.assertIn("lastRecognisedPrompt", lua_src)
        self.assertIn("captureTimeoutCount", lua_src)
        self.assertIn("looksLikePromptText", lua_src)
        self.assertIn("Last %d raw lines received:", lua_src)
        self.assertIn("capture_timeouts=%d", lua_src)
        self.assertIn("blocked_reason", lua_src)
        self.assertIn("last_decision", lua_src)
        self.assertIn("recent_decisions", lua_src)

    def test_unknown_lines_first_seen_preserved_and_class_exits_spell_help_classified(self) -> None:
        db = self.brain.db
        first_id = db.log_unknown_line("Mystery glow fades.", "Mystery glow fades.", "world")
        row1 = db.conn.execute(
            "SELECT first_seen, last_seen, seen_count FROM unknown_lines WHERE id = ?",
            (first_id,),
        ).fetchone()
        self.assertEqual(row1["seen_count"], 1)
        original_first_seen = row1["first_seen"]

        # Force distinct timestamp for second insert to ensure first_seen stays intact while last_seen updates
        db.conn.execute(
            "UPDATE unknown_lines SET first_seen = '2025-01-01T00:00:00Z', ts = '2025-01-01T00:00:00Z' WHERE id = ?",
            (first_id,),
        )
        db.conn.commit()
        db.log_unknown_line("  mystery   glow FADES. ", "  mystery   glow FADES. ", "world")
        row2 = db.conn.execute(
            "SELECT first_seen, last_seen, seen_count FROM unknown_lines WHERE id = ?",
            (first_id,),
        ).fetchone()
        self.assertEqual(row2["seen_count"], 2)
        self.assertEqual(row2["first_seen"], "2025-01-01T00:00:00Z")
        self.assertNotEqual(row2["last_seen"], "2025-01-01T00:00:00Z")

        # Clear unknown_lines and feed exits, spell affects, help output, greetings, tells, ambient
        db.conn.execute("DELETE FROM unknown_lines")
        db.conn.commit()
        classified_lines = [
            "Exits: north east south.",
            "[Exits: northeast southwest]",
            "You feel more armored.",
            "You are surrounded by a golden aura.",
            "No affects.",
            "Syntax: cast <spell> [target]",
            "See also: spells, practice",
            "+--------------------+",
            "A stray dog arrives from the north.",
            "Loriska flies south.",
            "Gurg looks up from his work momentarily as Moomo enters.",
            'Gurg tells you, "I make what can, so only take what need."',
            "The chest of armor in the corner beckons you near it.",
            "You do not see that here.",
            "Alas, you cannot go that way.",
        ]
        for line in classified_lines:
            self.brain.on_incoming_line(line, line, False)
        self.assertEqual(db.get_unknown_lines_distinct_count(unresolved_only=False), 0)

        from dod_bot_pkg.mapper import parse_look_block

        looked = parse_look_block(
            [
                "Loriska flies south.",
                "A stray dog arrives from the north.",
                "Temple Square",
                "A wide marble plaza stands beneath the sky.",
                "Exits: north south.",
            ]
        )
        self.assertEqual(looked.title, "Temple Square")

    def test_orchestrator_records_blocked_reason_decision_history_and_recovery(self) -> None:
        from dod_bot_pkg.planner import PlannedTask

        calls: list[str] = []

        class _FakePlanner:
            def __init__(self) -> None:
                self.mode = "idle"

            def plan_next_task(self, _st: dict) -> PlannedTask | None:
                if self.mode == "none":
                    return None
                if self.mode == "idle":
                    return PlannedTask(task_type="idle", category="hunting", reason="nothing_queued")
                return PlannedTask(task_type="travel", category="hunting", reason="explore_dead_end")

        class _FakeMapper:
            async def sync_current_room(self) -> dict:
                calls.append("sync_current_room")
                return {}

            async def explore(self, max_steps: int = 1) -> int:
                calls.append("explore")
                return 0

        async def _fake_gate_send(cmd: str, **_kw):
            calls.append(f"gate:{cmd}")
            return type("Res", (), {"outcome": "ok", "lines": []})()

        fake_planner = _FakePlanner()
        fake_mapper = _FakeMapper()
        orch = self.brain.orchestrator
        orch.planner = fake_planner
        orch.mapper = fake_mapper
        orch.bootstrap = None
        orig_send = orch.gate.send
        orch.gate.send = _fake_gate_send  # type: ignore[method-assign]
        try:
            orch.start("#botstart")

            async def run() -> None:
                # 1) idle task triggers blocked_reason + sync_current_room recovery
                r1 = await orch.step_once()
                self.assertEqual(r1["task"], "recovery")
                self.assertEqual(orch.blocked_reason, "nothing_queued")
                self.assertIn("recovery:", orch.last_decision)

                # 2) None plan triggers blocked_reason + next recovery (explore)
                fake_planner.mode = "none"
                r2 = await orch.step_once()
                self.assertEqual(r2["task"], "recovery")
                self.assertEqual(orch.blocked_reason, "planner_returned_none")

                # 3) explore returning 0 steps sets blocked_reason + runs gate:look recovery
                fake_planner.mode = "travel_zero"
                await orch.step_once()
                self.assertIn("no_task_or_unexplored_exit_available", orch.blocked_reason)

                # 4) Stuck recovery always populates blocked_reason & PAUSED_STUCK decision
                await orch._run_stuck_recovery()

            asyncio.run(run())
        finally:
            orch.gate.send = orig_send  # type: ignore[method-assign]

        self.assertEqual(calls[:4], ["sync_current_room", "explore", "explore", "gate:look"])
        self.assertTrue(orch.paused_stuck)
        self.assertEqual(orch.current_task, "PAUSED_STUCK")
        self.assertTrue(bool(orch.blocked_reason))

        status = orch.build_status_payload()
        self.assertEqual(status["blocked_reason"], orch.blocked_reason)
        self.assertTrue(status["last_decision"].startswith("PAUSED_STUCK:"))
        self.assertLessEqual(len(status["recent_decisions"]), 5)
        self.assertGreaterEqual(len(status["recent_decisions"]), 4)


if __name__ == "__main__":
    unittest.main()

