from __future__ import annotations

import asyncio
import sqlite3
import unittest
from typing import Any

from scripts.run_live_brain_test import monitor_until_target_level


class FakeClock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.now += float(seconds)


class FakeDatabase:
    def __init__(self) -> None:
        self.conn = sqlite3.connect(":memory:")
        for table in ("command_log", "decision_traces", "combat_logs", "level_up_events"):
            self.conn.execute(f"CREATE TABLE {table} (id INTEGER PRIMARY KEY)")
        self.conn.commit()
        self.state: dict[str, Any] = {
            "level": 2,
            "xp_cur": 100,
            "room_title": "Northern Outer Courtyard",
            "room_vnum": 1607,
        }

    def get_character_state(self) -> dict[str, Any]:
        return dict(self.state)

    def add_activity(self) -> None:
        self.conn.execute("INSERT INTO command_log DEFAULT VALUES")
        self.conn.execute("INSERT INTO decision_traces DEFAULT VALUES")
        self.conn.commit()


class FakeBrain:
    def __init__(self, db: FakeDatabase) -> None:
        self.db = db


class FakeOrchestrator:
    def __init__(self) -> None:
        self.running = True
        self.paused_stuck = False
        self.current_task = "hunting"
        self.current_reason = "test mob circuit"


class ProgressMonitorTests(unittest.TestCase):
    def test_monitor_stops_only_after_target_level_is_observed(self) -> None:
        clock = FakeClock()
        db = FakeDatabase()
        brain = FakeBrain(db)
        orch = FakeOrchestrator()

        async def advance(seconds: float) -> None:
            await clock.sleep(seconds)
            db.state["xp_cur"] = int(db.state["xp_cur"]) + 50
            db.add_activity()
            if clock.now >= 10:
                db.state["level"] = 5

        result = asyncio.run(
            monitor_until_target_level(
                brain,
                orch,
                target_level=5,
                max_seconds=30,
                max_idle_seconds=20,
                poll_interval=5,
                snapshot_interval=5,
                clock=clock,
                sleep=advance,
            )
        )
        self.assertTrue(result["target_reached"])
        self.assertEqual(result["final_state"]["level"], 5)
        self.assertEqual(result["stop_reason"], "target_level_reached")
        self.assertGreaterEqual(result["final_telemetry"]["command_log_count"], 2)
        self.assertGreaterEqual(len(result["snapshots"]), 2)
        db.conn.close()

    def test_monitor_reports_hard_duration_cap_without_faking_progress(self) -> None:
        clock = FakeClock()
        db = FakeDatabase()
        brain = FakeBrain(db)
        orch = FakeOrchestrator()

        async def advance_with_real_activity(seconds: float) -> None:
            await clock.sleep(seconds)
            db.add_activity()

        result = asyncio.run(
            monitor_until_target_level(
                brain,
                orch,
                target_level=5,
                max_seconds=10,
                max_idle_seconds=30,
                poll_interval=5,
                snapshot_interval=5,
                clock=clock,
                sleep=advance_with_real_activity,
            )
        )
        self.assertFalse(result["target_reached"])
        self.assertEqual(result["final_state"]["level"], 2)
        self.assertEqual(result["stop_reason"], "maximum_duration_reached")
        db.conn.close()

    def test_monitor_identifies_idle_bot_instead_of_waiting_full_duration(self) -> None:
        clock = FakeClock()
        db = FakeDatabase()
        brain = FakeBrain(db)
        orch = FakeOrchestrator()

        async def idle(seconds: float) -> None:
            await clock.sleep(seconds)

        result = asyncio.run(
            monitor_until_target_level(
                brain,
                orch,
                target_level=5,
                max_seconds=100,
                max_idle_seconds=10,
                poll_interval=5,
                snapshot_interval=5,
                clock=clock,
                sleep=idle,
            )
        )
        self.assertFalse(result["target_reached"])
        self.assertEqual(result["stop_reason"], "no_autonomous_activity_timeout")
        self.assertEqual(result["elapsed_seconds"], 10)
        db.conn.close()


if __name__ == "__main__":
    unittest.main()
