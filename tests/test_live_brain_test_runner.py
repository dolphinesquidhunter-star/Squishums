from __future__ import annotations

import asyncio
import inspect
import sqlite3
import unittest

from dod_bot_pkg.mapper import WorldMapper
from typing import Any

from scripts.run_live_brain_test import monitor_until_target_level


class _FakeDB:
    def __init__(self) -> None:
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("CREATE TABLE command_log (id INTEGER PRIMARY KEY)")
        self.conn.execute("CREATE TABLE decision_traces (seq INTEGER PRIMARY KEY)")
        self.conn.execute("CREATE TABLE combat_logs (id INTEGER PRIMARY KEY, result TEXT)")
        self.conn.execute("CREATE TABLE level_up_events (id INTEGER PRIMARY KEY)")
        self.conn.execute("CREATE TABLE death_analyses (id INTEGER PRIMARY KEY)")
        self.state: dict[str, Any] = {
            "level": 2,
            "xp_cur": 2000,
            "room_title": "Training Room",
            "room_vnum": 1729,
        }

    def get_character_state(self) -> dict[str, Any]:
        return dict(self.state)


class _FakeBrain:
    def __init__(self) -> None:
        self.db = _FakeDB()


class _FakeOrchestrator:
    def __init__(self) -> None:
        self.running = True
        self.current_task = "travel"
        self.current_reason = "test"
        self.paused_stuck = False
        self.stop_reason = ""
        self.kill_switch = False

    def stop(self, reason: str, *, kill_switch: bool = False) -> None:
        self.stop_reason = reason
        self.kill_switch = bool(kill_switch)
        self.running = False


class _FakeClock:
    def __init__(self, on_sleep: Any) -> None:
        self.now = 0.0
        self.on_sleep = on_sleep

    def __call__(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.now += float(seconds)
        self.on_sleep()


class LiveBrainTestRunnerTests(unittest.TestCase):
    def test_live_runner_uses_supported_mapper_sync_interface(self) -> None:
        parameters = inspect.signature(WorldMapper.sync_current_room).parameters
        self.assertIn("current_area", parameters)
        self.assertNotIn("observed_lines", parameters)

    def test_command_cap_stops_orchestrator_and_engages_kill_switch(self) -> None:
        brain = _FakeBrain()
        orchestrator = _FakeOrchestrator()

        def add_commands() -> None:
            brain.db.conn.executemany("INSERT INTO command_log DEFAULT VALUES", [(), ()])
            brain.db.conn.commit()

        clock = _FakeClock(add_commands)
        result = asyncio.run(
            monitor_until_target_level(
                brain,
                orchestrator,
                target_level=3,
                max_seconds=10,
                max_idle_seconds=10,
                max_commands=2,
                max_deaths=0,
                poll_interval=1,
                snapshot_interval=1,
                clock=clock,
                sleep=clock.sleep,
            )
        )
        self.assertFalse(result["target_reached"])
        self.assertEqual(result["stop_reason"], "command_limit_reached")
        self.assertEqual(result["commands_used"], 2)
        self.assertEqual(orchestrator.stop_reason, "live_test_command_limit")
        self.assertTrue(orchestrator.kill_switch)
        self.assertFalse(orchestrator.running)

    def test_deaths_are_telemetry_not_a_stop_condition_when_cap_is_disabled(self) -> None:
        brain = _FakeBrain()
        orchestrator = _FakeOrchestrator()

        def add_death_and_commands() -> None:
            brain.db.conn.execute("INSERT INTO death_analyses DEFAULT VALUES")
            brain.db.conn.executemany("INSERT INTO command_log DEFAULT VALUES", [(), ()])
            brain.db.conn.commit()

        clock = _FakeClock(add_death_and_commands)
        result = asyncio.run(
            monitor_until_target_level(
                brain, orchestrator, target_level=3, max_seconds=10,
                max_idle_seconds=10, max_commands=2, max_deaths=None,
                poll_interval=1, snapshot_interval=1, clock=clock, sleep=clock.sleep,
            )
        )
        self.assertEqual(result["stop_reason"], "command_limit_reached")
        self.assertEqual(result["deaths_during_window"], 1)
        self.assertIsNone(result["max_deaths"])
        self.assertTrue(orchestrator.kill_switch)

    def test_death_analysis_record_also_trips_death_cap(self) -> None:
        brain = _FakeBrain()
        orchestrator = _FakeOrchestrator()

        def record_death_analysis() -> None:
            brain.db.conn.execute("INSERT INTO death_analyses DEFAULT VALUES")
            brain.db.conn.commit()

        clock = _FakeClock(record_death_analysis)
        result = asyncio.run(
            monitor_until_target_level(
                brain,
                orchestrator,
                target_level=3,
                max_seconds=10,
                max_idle_seconds=10,
                max_commands=180,
                max_deaths=0,
                poll_interval=1,
                snapshot_interval=1,
                clock=clock,
                sleep=clock.sleep,
            )
        )
        self.assertFalse(result["target_reached"])
        self.assertEqual(result["stop_reason"], "death_limit_reached")
        self.assertEqual(result["deaths_during_window"], 1)
        self.assertEqual(orchestrator.stop_reason, "live_test_death_limit")
        self.assertTrue(orchestrator.kill_switch)
        self.assertFalse(orchestrator.running)

    def test_death_cap_stops_orchestrator_before_any_more_commands(self) -> None:
        brain = _FakeBrain()
        orchestrator = _FakeOrchestrator()

        def record_death() -> None:
            brain.db.conn.execute("INSERT INTO combat_logs(result) VALUES ('death')")
            brain.db.conn.commit()

        clock = _FakeClock(record_death)
        result = __import__("asyncio").run(
            monitor_until_target_level(
                brain,
                orchestrator,
                target_level=3,
                max_seconds=10,
                max_idle_seconds=10,
                max_commands=180,
                max_deaths=0,
                poll_interval=1,
                snapshot_interval=1,
                clock=clock,
                sleep=clock.sleep,
            )
        )
        self.assertFalse(result["target_reached"])
        self.assertEqual(result["stop_reason"], "death_limit_reached")
        self.assertEqual(result["deaths_during_window"], 1)
        self.assertEqual(result["commands_used"], 0)
        self.assertEqual(orchestrator.stop_reason, "live_test_death_limit")
        self.assertTrue(orchestrator.kill_switch)
        self.assertFalse(orchestrator.running)


if __name__ == "__main__":
    unittest.main()
