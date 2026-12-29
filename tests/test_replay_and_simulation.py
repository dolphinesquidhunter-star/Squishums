"""Tests for raw Telnet capture, deterministic replay, and closed-loop simulation."""

from __future__ import annotations

import asyncio
import base64
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from dod_bot_pkg.brain import BotBrain
from dod_bot_pkg.config import BotConfig
from dod_bot_pkg.db import BotDatabase
from dod_bot_pkg.login import LoginState
from dod_bot_pkg.replay_sim import (
    BUILTIN_SIM_SCENARIOS,
    FakeClock,
    ReplayRunner,
    SimExit,
    SimRoom,
    SimulatedMudWorld,
    SimulationIsolationError,
    TelnetCaptureRecorder,
    assert_simulation_sandbox_isolated,
    import_raw_telnet_transcript,
    run_all_simulation_scenarios,
)
from dod_bot_pkg.verification import REGISTERED_TESTS, VALID_EXEC_MODES, VerificationCoordinator
from dod_bot_pkg.verify_launcher import main as launcher_main, run_offline_replay_sim_report


def _make_cfg(tmp_dir: Path, name: str) -> BotConfig:
    return BotConfig(
        db_path=str(tmp_dir / name),
        env_file=str(tmp_dir / ".env.absent"),
        profiles_path=str(tmp_dir / "profiles.absent.json"),
        credentials_path=str(tmp_dir / "creds.absent.json"),
        non_combat_min_delay=0.0,
        non_combat_max_delay=0.0,
    )


class TestTelnetCaptureAndReplay(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.db_path = self.tmp_dir / "capture_ledger.db"
        self.db = BotDatabase(self.db_path)

    def tearDown(self) -> None:
        try:
            self.db.close()
        finally:
            self._tmp.cleanup()

    def test_capture_recorder_preserves_ansi_snapshots_and_scrubs_secrets(self) -> None:
        clock = FakeClock(1_750_001_000.0)
        secret = "SUPER_SECRET_TOKEN_987654"
        recorder = TelnetCaptureRecorder(
            self.db,
            label="unit_capture",
            source="unit_test",
            provenance="captured_raw",
            clock=clock,
            extra_secrets=[secret],
        )
        capture_id = recorder.start(metadata={"suite": "unit"})
        try:
            raw_chunk = f"\x1b[32mToken={secret} HP ok\x1b[0m\r\n".encode("utf-8")
            recorder.record_raw_bytes_chunk(raw_chunk)
            clock.advance(0.1)
            self.db.update_character_vitals(hp_cur=100, hp_max=200)
            pre_state, pre_room = TelnetCaptureRecorder.snapshot_state(self.db)
            self.db.update_character_vitals(hp_cur=145, hp_max=200)
            recorder.record_line_event(
                db=self.db,
                raw_ansi=f"\x1b[1;36mWelcome hero key={secret}\x1b[0m",
                plain_text=f"Welcome hero key={secret}",
                is_prompt_hint=False,
                parsed_kind="misc",
                pre_state=pre_state,
                pre_room=pre_room,
            )
        finally:
            recorder.stop(metadata_updates={"done": True})

        session = self.db.get_telnet_capture_session(capture_id)
        self.assertIsNotNone(session)
        assert session is not None
        self.assertEqual(session["provenance"], "captured_raw")
        self.assertEqual(session["event_count"], 2)

        events = self.db.get_telnet_capture_events(capture_id)
        self.assertEqual(len(events), 2)
        chunk_ev, line_ev = events[0], events[1]
        self.assertEqual(chunk_ev["direction"], "raw_bytes_chunk")
        decoded_chunk = base64.b64decode(chunk_ev["raw_b64"]).decode("utf-8", errors="replace")
        self.assertNotIn(secret, decoded_chunk)
        self.assertIn("\x1b[32m", decoded_chunk)

        self.assertIn("\x1b[1;36m", line_ev["raw_ansi"])
        self.assertNotIn(secret, line_ev["raw_ansi"])
        self.assertNotIn(secret, line_ev["plain_text"])
        pre_snap = json.loads(line_ev["pre_state_json"])
        post_snap = json.loads(line_ev["post_state_json"])
        self.assertEqual(pre_snap["hp_cur"], 100)
        self.assertEqual(post_snap["hp_cur"], 145)

    def test_import_transcript_and_replay_persists_across_reopen(self) -> None:
        # Split RFC 854 IAC WILL/GA negotiation, ANSI escape sequences, and prompt across chunks
        raw_chunks: list[str | bytes | tuple[float, str, bool]] = [
            b"\xff\xfb\x01\x1b[1;32mScore for SimHero\x1b[0m\r\n",
            b"Name: SimHero        Class: Warrior      Race: Human\r\n",
            b"Level: 10            Alignment: 250       Armor Class: -20\r\n",
            b"[Exits: north south]\r\n",
            b"\x1b[32m[BOT|160/200hp 0/0bp 90/100mana ",
            b"110/120mv 250 500/2000 day Room:3001]>\x1b[0m\xff\xf9",
        ]
        capture_id = import_raw_telnet_transcript(
            self.db,
            raw_chunks,
            label="split_iac_ansi",
            provenance="captured_raw",
        )
        res = ReplayRunner.replay_capture(
            self.db,
            capture_id,
            evaluate_planner=True,
            expected={"char_name": "SimHero", "level": 10, "hp_cur": 160, "hp_max": 200, "mv_cur": 110},
        )
        self.assertEqual(res["status"], "PASS", res.get("defects"))
        self.assertEqual(res["provenance"], "replay")
        self.assertEqual(res["checks_failed"], 0)
        sim_run_id = res["sim_run_id"]

        # Reopen SQLite file to verify persistence
        self.db.close()
        self.db = BotDatabase(self.db_path)
        run_row = self.db.get_sim_verification_run(sim_run_id)
        self.assertIsNotNone(run_row)
        assert run_row is not None
        self.assertEqual(run_row["status"], "PASS")
        self.assertEqual(run_row["provenance"], "replay")
        steps = self.db.get_sim_verification_steps(sim_run_id)
        self.assertGreaterEqual(len(steps), 1)

    def test_directional_log_lines_replay_only_server_input(self) -> None:
        entries: list[
            str
            | bytes
            | tuple[float, str, bool]
            | tuple[float, str, bool, str]
        ] = [
            (0.1, "Log session starting at 12:00", False, "metadata"),
            (0.2, "slist mage", False, "outbound"),
            (0.3, "Score for ReplayHero", False, "inbound"),
            (0.4, "Name: ReplayHero Class: Warrior Race: Human", False, "inbound"),
            (0.5, "Level: 5 Alignment: 0", False, "inbound"),
            (0.6, "[BOT|160/200hp 0/0bp 90/100mana 110/120mv 0 500/2000 day Room:3001]>", True, "inbound"),
        ]
        capture_id = import_raw_telnet_transcript(
            self.db,
            entries,
            label="directional_log",
            provenance="captured_raw",
        )

        events = self.db.get_telnet_capture_events(capture_id)
        self.assertEqual(
            [event["direction"] for event in events],
            ["metadata", "outbound", "inbound", "inbound", "inbound", "inbound"],
        )
        result = ReplayRunner.replay_capture(
            self.db,
            capture_id,
            expected={"char_name": "ReplayHero", "level": 5, "hp_cur": 160},
            allow_unknown_lines=0,
        )

        self.assertEqual(result["status"], "PASS", result.get("defects"))
        self.assertEqual(result["steps_executed"], len(entries))
        self.assertEqual(result["commands_issued"], 0)
        steps = self.db.get_sim_verification_steps(result["sim_run_id"])
        self.assertEqual(
            [step["parsed_events"][0]["source_direction"] for step in steps],
            [event["direction"] for event in events],
        )
        self.assertIsNone(steps[0]["decision_task"])
        self.assertIsNone(steps[1]["decision_task"])

    def test_import_rejects_invalid_direction_without_partial_capture(self) -> None:
        capture_id = "invalid_direction"
        with self.assertRaisesRegex(ValueError, "Unsupported transcript direction"):
            import_raw_telnet_transcript(
                self.db,
                [(0.1, "not a valid event", False, "sideways")],
                capture_id=capture_id,
            )
        self.assertIsNone(self.db.get_telnet_capture_session(capture_id))

    def test_provenance_guards_reject_live_and_empirical(self) -> None:
        for forbidden in ("live_mud", "empirical"):
            with self.assertRaises(ValueError):
                self.db.start_sim_verification_run(
                    f"bad_{forbidden}",
                    mode="closed_loop_sim",
                    scenario_name="bad",
                    seed=1,
                    provenance=forbidden,
                )
            with self.assertRaises(ValueError):
                TelnetCaptureRecorder(self.db, provenance=forbidden)


class TestSimulationIsolationAndRegression(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_simulation_isolated_brain_blocks_network_and_locks_bridge(self) -> None:
        sent: list[str] = []

        async def _sim_send(cmd: str) -> None:
            sent.append(cmd)

        brain = BotBrain(
            config=_make_cfg(self.tmp_dir, "iso.db"),
            simulation_isolated=True,
            sim_transport_send=_sim_send,
        )
        try:
            self.assertEqual(brain._bridge_host, "simulation")
            self.assertEqual(brain._bridge_port, 0)
            self.assertEqual(brain._bridge_token, "")
            assert_simulation_sandbox_isolated(brain)

            with self.assertRaises(RuntimeError):
                asyncio.run(brain.run())

            closed = []
            writes: list[bytes] = []
            dummy_writer = SimpleNamespace(
                close=lambda: closed.append(True),
                is_closing=lambda: False,
                write=lambda data: writes.append(data),
                drain=lambda: asyncio.sleep(0),
            )
            with self.assertRaises(RuntimeError):
                asyncio.run(brain.handle_client(None, dummy_writer))  # type: ignore[arg-type]
            self.assertEqual(closed, [True])

            # _write_json is a no-op and _send_transport_command refuses sending if a writer is attached
            brain.writer = dummy_writer  # type: ignore[assignment]
            asyncio.run(brain._write_json({"type": "command", "command": "look"}))
            self.assertEqual(writes, [])
            with self.assertRaises(RuntimeError):
                asyncio.run(brain._send_transport_command("look"))
            self.assertEqual(sent, [])

            # Once cleared, outgoing transport command goes strictly to the simulation sink
            brain.writer = None
            asyncio.run(brain._send_transport_command("look"))
            self.assertEqual(sent, ["look"])
        finally:
            brain.db.close()

    def test_non_isolated_brain_refuses_simulation_transport_binding(self) -> None:
        brain = BotBrain(
            config=_make_cfg(self.tmp_dir, "live.db"),
            simulation_isolated=False,
        )
        try:
            with self.assertRaises(SimulationIsolationError):
                assert_simulation_sandbox_isolated(brain)
            with self.assertRaises(RuntimeError):
                brain.bind_simulation_transport(lambda _cmd: True)
        finally:
            brain.db.close()

    def test_escape_pocket_recovers_from_limbo_when_mapper_room_key_is_stale(self) -> None:
        clock = FakeClock(1_750_002_000.0)
        world = SimulatedMudWorld(
            seed=99,
            clock=clock,
            initial_char={"char_name": "VoidWalker", "level": 10, "hp_cur": 180, "hp_max": 200, "current_vnum": 2},
        )
        world.add_room(
            SimRoom(
                vnum=2,
                title="Limbo",
                area="Limbo",
                description="You are floating in a formless void, detached from all sensation.",
                exits={},
            )
        )
        world.add_room(
            SimRoom(
                vnum=3001,
                title="Recall Altar",
                area="Midgaard",
                description="A peaceful marble altar.",
                exits={"north": SimExit(direction="north", to_vnum=3001)},
            )
        )
        world.current_vnum = 2
        brain = BotBrain(
            config=_make_cfg(self.tmp_dir, "limbo.db"),
            simulation_isolated=True,
            sim_transport_send=world.transport_send,
            clock=clock,
            wall_clock=clock,
        )
        try:
            world.bind_brain(brain)
            brain.login.state = LoginState.LOGGED_IN
            brain.login._logged_in_event.set()
            brain.kill_switch_active = False
            brain.orchestrator.start("#botstart_sim")
            brain.db.set_kv("recall_room_key", "3001::Recall Altar::Midgaard")
            brain.db.upsert_room(3001, "Recall Altar", "Midgaard")
            brain.mapper.current_room_key = "3001::Recall Altar::Midgaard"
            # Passive void warp updated character_state.room_vnum to 2 without changing mapper.current_room_key
            brain.db.update_character_vitals(room_vnum=2, room_title="Recall Altar", position="standing")
            result = asyncio.run(brain.mapper.escape_pocket(max_steps=6))
            self.assertTrue(result.get("escaped"), result)
            self.assertEqual(world.current_vnum, 3001)
            self.assertIn("myrlith", [c.strip().lower() for c in world.commands_received])
        finally:
            brain.db.close()


class TestBuiltinScenariosAndIntegration(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_all_builtin_scenarios_pass_and_write_ledger(self) -> None:
        ledger_db = BotDatabase(self.tmp_dir / "ledger.db")
        try:
            summary = run_all_simulation_scenarios(ledger_db, seed=4242)
            self.assertEqual(summary["total_scenarios"], len(BUILTIN_SIM_SCENARIOS))
            self.assertEqual(summary["total_scenarios"], 12)
            self.assertTrue(summary["all_passed"], summary["defects"])
            self.assertEqual(summary["checks_failed"], 0)
            self.assertEqual(summary["defects"], [])

            rows = ledger_db.list_sim_verification_runs(limit=50)
            self.assertEqual(len(rows), len(BUILTIN_SIM_SCENARIOS))
            for row in rows:
                self.assertIn(row["provenance"], {"replay", "simulated"})
                self.assertEqual(row["status"], "PASS")
        finally:
            ledger_db.close()

    def test_seeded_chaos_endurance_is_deterministic(self) -> None:
        r1 = run_all_simulation_scenarios(None, seed=4242, scenario_filter=["seeded_chaos_endurance"])
        r2 = run_all_simulation_scenarios(None, seed=4242, scenario_filter=["seeded_chaos_endurance"])
        self.assertTrue(r1["all_passed"])
        self.assertTrue(r2["all_passed"])
        s1, s2 = r1["results"][0], r2["results"][0]
        self.assertEqual(s1["status"], s2["status"])
        self.assertEqual(s1["steps_executed"], s2["steps_executed"])
        self.assertEqual(s1["commands_issued"], s2["commands_issued"])
        self.assertEqual(s1["checks_passed"], s2["checks_passed"])
        self.assertEqual(s1["checks_failed"], s2["checks_failed"])

    def test_verification_coordinator_replay_sim_mode_and_isolation(self) -> None:
        self.assertIn("replay_sim", VALID_EXEC_MODES)
        by_id = {t.test_id: t for t in REGISTERED_TESTS}
        self.assertIn("sim.telnet_replay_pipeline", by_id)
        self.assertIn("sim.closed_loop_scenarios", by_id)
        self.assertEqual(by_id["sim.telnet_replay_pipeline"].execution_mode, "replay_sim")
        self.assertEqual(by_id["sim.closed_loop_scenarios"].execution_mode, "replay_sim")

        brain = BotBrain(
            config=_make_cfg(self.tmp_dir, "coord.db"),
            simulation_isolated=True,
            sim_transport_send=lambda _cmd: True,
        )
        try:
            # Snapshot production gameplay/knowledge counts before running sim checks
            before_rooms = brain.db.conn.execute("SELECT COUNT(*) FROM rooms").fetchone()[0]
            before_claims = brain.db.conn.execute("SELECT COUNT(*) FROM knowledge_claims").fetchone()[0]
            before_char = dict(brain.db.get_character_state())

            coord = VerificationCoordinator(brain)
            coord.register_all_tests()

            spec_replay = by_id["sim.telnet_replay_pipeline"]
            spec_closed = by_id["sim.closed_loop_scenarios"]
            res_replay = asyncio.run(coord._test_sim_telnet_replay_pipeline(spec_replay, {"sim_seed": 4242}))
            res_closed = asyncio.run(coord._test_sim_closed_loop_scenarios(spec_closed, {"sim_seed": 4242}))
            self.assertEqual(res_replay["status"], "PASS", res_replay)
            self.assertEqual(res_closed["status"], "PASS", res_closed)

            for spec, res in ((spec_replay, res_replay), (spec_closed, res_closed)):
                brain.db.upsert_verification_result(
                    test_id=spec.test_id,
                    suite=spec.suite,
                    title=spec.title,
                    risk_level=spec.risk_level,
                    execution_mode=spec.execution_mode,
                    status=res["status"],
                    confidence=res["confidence"],
                    evidence_summary=res["evidence_summary"],
                    evidence=res["evidence"],
                )

            status = coord.get_status()
            self.assertIn("replay_sim", status["by_execution_mode"])
            self.assertEqual(status["by_execution_mode"]["replay_sim"].get("PASS"), 2)

            report_info = coord.generate_and_save_report(report_dir=self.tmp_dir)
            self.assertEqual(report_info["summary"]["replay_sim_counts"].get("PASS"), 2)
            report_text = Path(report_info["report_path"]).read_text(encoding="utf-8")
            self.assertIn("replay_sim", report_text)
            self.assertIn("NEVER", report_text.upper())

            # Production gameplay/knowledge tables remain untouched
            after_rooms = brain.db.conn.execute("SELECT COUNT(*) FROM rooms").fetchone()[0]
            after_claims = brain.db.conn.execute("SELECT COUNT(*) FROM knowledge_claims").fetchone()[0]
            after_char = dict(brain.db.get_character_state())
            self.assertEqual(before_rooms, after_rooms)
            self.assertEqual(before_claims, after_claims)
            self.assertEqual(before_char, after_char)
        finally:
            brain.db.close()

    def test_verify_launcher_offline_replay_sim_report_and_cli(self) -> None:
        out = run_offline_replay_sim_report(self.tmp_dir, seed=4242)
        self.assertTrue(out["ok"], out["summary"]["defects"])
        stamped = Path(out["report_path"])
        latest = Path(out["latest_report_path"])
        self.assertTrue(stamped.exists())
        self.assertTrue(latest.exists())
        content = latest.read_text(encoding="utf-8")
        self.assertIn("Execution Mode    : replay_sim", content)
        self.assertIn("NEVER counts as live MUD verification", content)
        self.assertIn(f"{len(BUILTIN_SIM_SCENARIOS)}/{len(BUILTIN_SIM_SCENARIOS)} PASS", content)

        cli_dir = self.tmp_dir / "cli_out"
        cli_dir.mkdir(parents=True, exist_ok=True)
        rc = launcher_main(["--dir", str(cli_dir), "--replay-sim-only", "--sim-seed", "4242"])
        self.assertEqual(rc, 0)
        self.assertTrue((cli_dir / "Replay_Sim_Report_Latest.txt").exists())


if __name__ == "__main__":
    unittest.main()
