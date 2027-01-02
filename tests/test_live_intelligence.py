"""Unit & integration tests for live-data intelligence, anti-loop, diagnosis, and safe remediation."""

from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path

from dod_bot_pkg.brain import BotBrain
from dod_bot_pkg.command_gate import FailedActionError
from dod_bot_pkg.config import BotConfig
from dod_bot_pkg.db import BotDatabase
from dod_bot_pkg.live_intelligence import LiveIntelligenceEngine
from dod_bot_pkg.login import LoginState
from dod_bot_pkg.replay_sim import FakeClock, TelnetCaptureRecorder
from dod_bot_pkg.telnet_client import TelnetLineClient


def _make_cfg(tmp_dir: Path, name: str = "live_intel.db") -> BotConfig:
    return BotConfig(
        db_path=str(tmp_dir / name),
        env_file=str(tmp_dir / ".env.absent"),
        profiles_path=str(tmp_dir / "profiles.absent.json"),
        credentials_path=str(tmp_dir / "creds.absent.json"),
        non_combat_min_delay=0.0,
        non_combat_max_delay=0.0,
    )


class TestSinglePassCaptureAndDecisionTrace(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.clock = FakeClock(1_750_010_000.0)
        self.db_path = self.tmp_dir / "intel.db"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_telnet_raw_observer_feeds_brain_exactly_once_without_duplicate_mutation(self) -> None:
        brain = BotBrain(_make_cfg(self.tmp_dir, "single_pass.db"), clock=self.clock, wall_clock=self.clock)
        try:
            cap_id = brain.ensure_live_capture_started(label="unit_live", source="telnet_test")
            self.assertIsNotNone(cap_id)
            assert cap_id is not None

            process_calls = 0
            orig_process = brain.process_parsed_event

            def _counting_process(evt):
                nonlocal process_calls
                process_calls += 1
                return orig_process(evt)

            brain.process_parsed_event = _counting_process  # type: ignore[method-assign]

            client = TelnetLineClient(
                on_line=lambda raw, plain, hint: brain.on_incoming_line(raw, plain, is_prompt_hint=hint),
            )
            brain.live_intel.attach_to_telnet_client(client, capture_recorder=brain._capture_recorder)

            chunk1 = b"\xff\xfb\x01\x1b[32m[BOT|150/200hp 0/0bp 80/100mana 120/120mv 0 100/1000 day Room:3001]>\x1b[0m\xff\xf9"
            chunk2 = b"<BOTF|140/200hp 0/0bp 80/100mana 120/120mv 0 100/1000 day Room:3001\r\nOpp:scratched>\r\n"
            client._feed_bytes(chunk1)
            client._feed_bytes(chunk2)

            self.assertEqual(brain.live_intel.raw_chunks_observed, 2)
            self.assertEqual(brain.live_intel.raw_bytes_observed, len(chunk1) + len(chunk2))
            self.assertEqual(brain.db.get_character_state()["hp_cur"], 140)
            # Only 2 parsed prompt events processed (no double mutation from capture/reassembly)
            self.assertEqual(process_calls, 2)

            events = brain.db.get_telnet_capture_events(cap_id)
            directions = [e["direction"] for e in events]
            self.assertEqual(directions.count("raw_bytes_chunk"), 2)
            # Partial wrapped prompt head + continuation recorded once without extra synthetic copy
            kinds = [e["parsed_kind"] for e in events if e["direction"] != "raw_bytes_chunk"]
            self.assertIn("partial_prompt_head", kinds)
            self.assertIn("partial_prompt_continuation", kinds)
            self.assertEqual(len(kinds), 3)
        finally:
            brain.db.close()

    def test_where_anti_loop_blocks_repeat_even_when_hp_prompt_ticks(self) -> None:
        sent: list[str] = []

        async def _fake_transport(cmd: str) -> list[str]:
            sent.append(cmd)
            return [
                "Players near you in Midgaard:",
                "  SimHero      Recall Altar",
            ]

        brain = BotBrain(_make_cfg(self.tmp_dir, "where_loop.db"), clock=self.clock, wall_clock=self.clock)
        try:
            brain.gate._transport_send = _fake_transport
            brain.kill_switch_active = False
            brain.db.update_character_vitals(
                room_vnum=3001,
                room_key="3001::Recall Altar::Midgaard",
                room_area="Midgaard",
                hp_cur=150,
                hp_max=200,
                last_prompt="[BOT|150/200hp]>",
            )

            with brain.live_intel.enter_objective(
                objective="Hunt goblin",
                task_type="discover_mob",
                reason="locate target in area",
                target="goblin",
            ):
                res1 = asyncio.run(brain.gate.send("where", cooldown_key="hunting:where"))
                self.assertEqual(res1.outcome, "ok")
                self.assertEqual(len(sent), 1)

                # Simulate HP regen tick drifting CommandGate's legacy last_prompt/hp fingerprint
                self.clock.advance(2.0)
                brain.db.update_character_vitals(hp_cur=155, last_prompt="[BOT|155/200hp]>")

                with self.assertRaises(FailedActionError) as ctx_err:
                    asyncio.run(brain.gate.send("where", cooldown_key="hunting:where"))
                self.assertIn("redundant", str(ctx_err.exception).lower())
                self.assertEqual(len(sent), 1)

                # Changing area invalidates semantic redundancy -> new info expected
                brain.db.update_character_vitals(
                    room_vnum=4001,
                    room_key="4001::Forest Path::Darkwood",
                    room_area="Darkwood",
                )
                res2 = asyncio.run(brain.gate.send("where", cooldown_key="hunting:where"))
                self.assertEqual(res2.outcome, "ok")
                self.assertEqual(len(sent), 2)

            traces = brain.db.list_decision_traces(command_norm="where", limit=10)
            self.assertEqual(len(traces), 3)
            outcomes = {t["gate_outcome"] for t in traces}
            self.assertEqual(outcomes, {"ok", "blocked_redundant"})
            blocked = [t for t in traces if t["gate_outcome"] == "blocked_redundant"][0]
            self.assertEqual(blocked["originating_objective"], "Hunt goblin")
            self.assertEqual(blocked["planner_target"], "goblin")
            self.assertEqual(blocked["provenance"], "observed")
            self.assertFalse(blocked["new_info_expected"])

            diags = brain.db.list_autonomous_diagnoses(category="repeated_where")
            self.assertEqual(len(diags), 1)
            self.assertEqual(diags[0]["responsible_module"], "dod_bot_pkg/hunting.py")
            self.assertEqual(diags[0]["responsible_symbol"], "HuntingManager.query_where_targets")
            self.assertEqual(diags[0]["alternative_action"], "reuse_cached_area_and_advance_unvisited_exit")
        finally:
            brain.db.close()

    def test_mapper_and_hunting_where_caches_prevent_redundant_wire_calls(self) -> None:
        sent: list[str] = []

        async def _fake_transport(cmd: str) -> list[str]:
            sent.append(cmd)
            return [
                "Players near you in Temple of Knat:",
                "  A cellar rat       Temple Cellar",
            ]

        brain = BotBrain(_make_cfg(self.tmp_dir, "where_cache.db"), clock=self.clock, wall_clock=self.clock)
        try:
            brain.gate._transport_send = _fake_transport
            brain.kill_switch_active = False
            brain.db.conn.execute(
                "INSERT OR REPLACE INTO command_registry (command_name, help_verified, first_seen, last_seen) "
                "VALUES ('where', 1, '2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00')"
            )
            brain.db.conn.commit()
            brain.db.update_character_vitals(
                room_vnum=100,
                room_key="100::Entrance::Temple of Knat",
                room_area="Temple of Knat",
            )

            a1 = asyncio.run(brain.mapper._resolve_area_via_where("Unknown Area"))
            a2 = asyncio.run(brain.mapper._resolve_area_via_where("Unknown Area"))
            self.assertEqual(a1, a2)
            self.assertEqual(len(sent), 1)

            # Advance past TTL so hunting queries once, then reuses cached inhabitants
            self.clock.advance(65.0)
            h1 = asyncio.run(brain.hunting.query_where_targets("rat"))
            h2 = asyncio.run(brain.hunting.query_where_targets("rat"))
            self.assertEqual(h1, h2)
            self.assertEqual(len(sent), 2)

            # Verify mob kill/arrival epoch bump invalidates hunting cache immediately
            brain.live_intel.observe_processed_line("A cellar rat arrives from the north.")
            h3 = asyncio.run(brain.hunting.query_where_targets("rat"))
            self.assertEqual(len(h3), len(h1))
            self.assertEqual(len(sent), 3)
        finally:
            brain.db.close()


    def test_time_and_weather_queries_are_not_cross_suppressed(self) -> None:
        sent: list[str] = []

        async def _fake_transport(cmd: str) -> list[str]:
            sent.append(cmd)
            if cmd == "time":
                return ["It is noon on the Day of Freedom."]
            if cmd == "weather":
                return ["The sky is clear."]
            return []

        brain = BotBrain(_make_cfg(self.tmp_dir, "world_meta_queries.db"), clock=self.clock, wall_clock=self.clock)
        try:
            brain.gate._transport_send = _fake_transport
            brain.kill_switch_active = False

            time_result = asyncio.run(brain.gate.send("time", cooldown_key="test:time"))
            weather_result = asyncio.run(brain.gate.send("weather", cooldown_key="test:weather"))

            self.assertEqual(time_result.outcome, "ok")
            self.assertEqual(weather_result.outcome, "ok")
            self.assertEqual(sent, ["time", "weather"])
        finally:
            brain.db.close()


class TestAutonomousDiagnosisAndSafeRemediation(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.clock = FakeClock(1_750_020_000.0)
        self.db_path = self.tmp_dir / "diag.db"
        self.db = BotDatabase(self.db_path, wall_clock=self.clock)

        # Create isolated synthetic repo layout under tmp_dir for safe patch lifecycle testing
        pkg = self.tmp_dir / "dod_bot_pkg"
        pkg.mkdir(parents=True, exist_ok=True)
        (pkg / "sample_worker.py").write_text("VALUE = 1\n", encoding="utf-8")
        (pkg / "command_gate.py").write_text("MAX_SAME_FINGERPRINT_IN_WINDOW = 3\n", encoding="utf-8")
        (pkg / "guarded_worker.py").write_text("STOP_CMD = '#botstop'\n", encoding="utf-8")

        self.intel = LiveIntelligenceEngine(
            self.db,
            simulation_isolated=False,
            repo_root=self.tmp_dir,
            clock=self.clock,
            wall_clock=self.clock,
        )

    def tearDown(self) -> None:
        try:
            self.db.close()
        finally:
            self._tmp.cleanup()

    def test_diagnoses_categories_recurrence_and_persistence_across_restart(self) -> None:
        pre = {
            "room_key": "3001::Altar::Midgaard",
            "room_vnum": 3001,
            "room_area": "Midgaard",
            "room_title": "Altar",
            "position": "standing",
            "in_combat": False,
        }
        # 1. Invalid movement (twice -> recurrence_count=2)
        for _ in range(2):
            self.intel.record_command_trace(
                command="north",
                cooldown_key="mapper:move",
                outcome="refused_move",
                lines=["Alas, you cannot go that way."],
                pre_state=pre,
                post_state=pre,
                failure_reason="Alas, you cannot go that way.",
            )
        # 2. Inappropriate target
        self.intel.record_command_trace(
            command="kill goblin",
            cooldown_key="combat:kill",
            outcome="failed",
            lines=["They aren't here."],
            pre_state=pre,
            post_state=pre,
            failure_reason="They aren't here",
        )
        # 3. Incorrect state update (directional move returned exits but room state stayed identical)
        self.intel.record_command_trace(
            command="east",
            cooldown_key="mapper:move",
            outcome="ok",
            lines=["Market Square", "[Exits: north south east west]"],
            pre_state=pre,
            post_state=pre,
        )
        # 4. Unsafe area refusal
        self.intel.record_command_trace(
            command="west",
            cooldown_key="mapper:move",
            outcome="refused_move",
            lines=["You must be level 30 to enter."],
            pre_state=pre,
            post_state=pre,
            failure_reason="You must be level 30",
        )
        # 5. Stalled objective across 5 identical cycles
        stall = None
        for _ in range(5):
            stall = self.intel.record_objective_cycle(
                task_type="explore",
                reason="map frontier",
                target=None,
                pre_state=pre,
                post_state=pre,
            )
        self.assertIsNotNone(stall)
        assert stall is not None
        self.assertEqual(stall["category"], "stalled_objective")

        # Reopen SQLite database to confirm persistence across restart
        self.db.close()
        self.db = BotDatabase(self.db_path, wall_clock=self.clock)
        cats = {d["category"]: d for d in self.db.list_autonomous_diagnoses(limit=20)}
        self.assertIn("invalid_movement", cats)
        self.assertEqual(cats["invalid_movement"]["recurrence_count"], 2)
        self.assertIn("inappropriate_target", cats)
        self.assertIn("incorrect_state_update", cats)
        self.assertIn("unsafe_area", cats)
        self.assertIn("stalled_objective", cats)

    def test_remediation_blocks_unauthorized_active_path_protected_files_and_fake_live_verify(self) -> None:
        pre = {"room_key": "1::Room::Area", "room_vnum": 1, "room_area": "Area"}
        tr = self.intel.record_command_trace(
            command="kick rat",
            cooldown_key="combat:kick",
            outcome="failed",
            lines=["They aren't here."],
            pre_state=pre,
            post_state=pre,
            failure_reason="They aren't here",
        )
        diag_id = tr["diagnosis"]["diagnosis_id"]

        # Protected safety file refused
        rem_gate = self.intel.propose_remediation(
            diagnosis_id=diag_id,
            target_module="dod_bot_pkg/command_gate.py",
            target_symbol="CommandGate.send",
            description="attempt gate edit",
            patch_summary="test",
        )
        res_gate = self.intel.apply_authorized_remediation(
            rem_gate["remediation_id"],
            old_text="MAX_SAME_FINGERPRINT_IN_WINDOW = 3",
            new_text="MAX_SAME_FINGERPRINT_IN_WINDOW = 99",
            authorized=True,
            authorized_by="owner",
        )
        self.assertEqual(res_gate["status"], "blocked_protected_file")

        # Removing #botstop token refused
        rem_tok = self.intel.propose_remediation(
            diagnosis_id=diag_id,
            target_module="dod_bot_pkg/guarded_worker.py",
            target_symbol="STOP_CMD",
            description="remove botstop",
            patch_summary="test",
        )
        res_tok = self.intel.apply_authorized_remediation(
            rem_tok["remediation_id"],
            old_text="STOP_CMD = '#botstop'",
            new_text="STOP_CMD = ''",
            authorized=True,
            authorized_by="owner",
        )
        self.assertEqual(res_tok["status"], "blocked_protected_file")

        # Normal target module
        rem = self.intel.propose_remediation(
            diagnosis_id=diag_id,
            target_module="dod_bot_pkg/sample_worker.py",
            target_symbol="VALUE",
            description="bump value to 2",
            patch_summary="VALUE 1 -> 2",
        )
        # 1. Unauthorized refused
        r_unauth = self.intel.apply_authorized_remediation(
            rem["remediation_id"],
            old_text="VALUE = 1\n",
            new_text="VALUE = 2\n",
            authorized=False,
            authorized_by="",
        )
        self.assertEqual(r_unauth["status"], "blocked_unauthorized")

        # 2. Active execution path refused
        with self.intel.enter_objective(
            objective="run worker",
            task_type="custom",
            module="dod_bot_pkg/sample_worker.py",
            method="run",
        ):
            r_active = self.intel.apply_authorized_remediation(
                rem["remediation_id"],
                old_text="VALUE = 1\n",
                new_text="VALUE = 2\n",
                authorized=True,
                authorized_by="owner",
            )
            self.assertEqual(r_active["status"], "blocked_active_path")

        # 3. Syntax error auto-rolls back and preserves original file
        with self.assertRaises(Exception):
            self.intel.apply_authorized_remediation(
                rem["remediation_id"],
                old_text="VALUE = 1\n",
                new_text="VALUE = (\n",
                authorized=True,
                authorized_by="owner",
            )
        self.assertEqual((self.tmp_dir / "dod_bot_pkg" / "sample_worker.py").read_text(encoding="utf-8"), "VALUE = 1\n")

        # 4. Authorized edit while inactive succeeds with backup + pending restart
        r_ok = self.intel.apply_authorized_remediation(
            rem["remediation_id"],
            old_text="VALUE = 1\n",
            new_text="VALUE = 2\n",
            authorized=True,
            authorized_by="owner",
        )
        self.assertEqual(r_ok["status"], "applied_pending_restart")
        self.assertTrue(r_ok["restart_required"])
        self.assertTrue(Path(r_ok["backup_path"]).exists())

        # 5. Offline simulation / unit test CANNOT be recorded as live_verified
        with self.assertRaises(ValueError):
            self.intel.record_live_verification(
                diagnosis_id=diag_id,
                remediation_id=rem["remediation_id"],
                evidence_source="offline_simulation",
                provenance="simulated",
                outcome="live_verified",
                reason="fake promotion",
            )
        with self.assertRaises(ValueError):
            self.intel.record_live_verification(
                diagnosis_id=diag_id,
                remediation_id=rem["remediation_id"],
                evidence_source="live_mud_response",
                provenance="observed",
                outcome="live_verified",
                reason="before restart must fail",
            )

        # 6. Regression verification records locally_verified; post-restart live evidence records live_verified
        self.intel.mark_restart_completed(rem["remediation_id"])
        r_reg = self.intel.record_regression_verification(
            rem["remediation_id"], passed=True, tests_run=5, evidence_source="unit_test"
        )
        self.assertEqual(r_reg["status"], "regression_verified")
        self.intel.record_live_verification(
            diagnosis_id=diag_id,
            remediation_id=rem["remediation_id"],
            evidence_source="live_mud_response",
            provenance="observed",
            outcome="live_verified",
            reason="confirmed on real server response",
            trace_id=tr["trace_id"],
        )
        self.assertEqual(self.db.get_remediation_record(rem["remediation_id"])["status"], "live_verified")


if __name__ == "__main__":
    unittest.main()
