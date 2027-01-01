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


    def test_command_flood_does_not_reset_progress_idle_timeout(self) -> None:
        clock = FakeClock()
        db = FakeDatabase()
        brain = FakeBrain(db)
        orch = FakeOrchestrator()

        async def command_flood_without_progress(seconds: float) -> None:
            await clock.sleep(seconds)
            db.add_activity()  # Commands/decisions increase, but XP/room/kill do not.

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
                sleep=command_flood_without_progress,
            )
        )
        self.assertFalse(result["target_reached"])
        self.assertEqual(result["stop_reason"], "no_autonomous_activity_timeout")
        self.assertEqual(result["elapsed_seconds"], 10)
        self.assertGreater(result["final_telemetry"]["command_log_count"], 0)
        db.conn.close()



    def test_command_flood_does_not_reset_progress_idle_timeout(self) -> None:
        clock = FakeClock()
        db = FakeDatabase()
        brain = FakeBrain(db)
        orch = FakeOrchestrator()

        async def command_flood_without_progress(seconds: float) -> None:
            await clock.sleep(seconds)
            db.add_activity()  # Commands/decisions increase, but XP/room/kill do not.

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
                sleep=command_flood_without_progress,
            )
        )
        self.assertFalse(result["target_reached"])
        self.assertEqual(result["stop_reason"], "no_autonomous_activity_timeout")
        self.assertEqual(result["elapsed_seconds"], 10)
        self.assertGreater(result["final_telemetry"]["command_log_count"], 0)
        db.conn.close()


    def test_level5_acceptance_requires_complete_avatar_route_and_verified_kill(self) -> None:
        command_rows = [
            {"command": "say I need a weapon", "response_excerpt": "Gurg hands you a steel longsword."},
            {"command": "inventory", "response_excerpt": "a steel longsword"},
            {"command": "wield longsword", "response_excerpt": "You wield a steel longsword."},
            {"command": "equipment", "response_excerpt": "<wielded> a steel longsword"},
            {"command": "southwest", "response_excerpt": "A Plain Underground Room, before the Smithy"},
            {"command": "southwest", "response_excerpt": "Underground Hideout (#1716)"},
            {"command": "up", "response_excerpt": "Hidden Tunnel (#1713)"},
            {"command": "west", "response_excerpt": "Southeast Outer Courtyard (#1605)"},
            {"command": "consider hobgoblin", "response_excerpt": "The hobgoblin looks like an easy match."},
            {"command": "kill hobgoblin", "response_excerpt": "The hobgoblin is DEAD!!"},
        ]
        result = evaluate_level5_acceptance(
            target_level_verified=True,
            return_to_avatar_step={
                "status": "done",
                "detail_json": json.dumps({
                    "title": "Underground Hideout",
                    "room_vnum": 1716,
                    "avatar_confirmed": True,
                    "path": ["southwest", "southwest"],
                }),
            },
            equipped_gear=[
                {"slot": "wield", "item_name": "a steel longsword"},
                {"slot": "body", "item_name": "an iron breastplate"},
                {"slot": "legs", "item_name": "leather leggings"},
            ],
            commands=command_rows,
            kill_count_delta=1,
            kill_xp_delta=100,
        )
        self.assertTrue(result["passed"], result["failed_checks"])

    def test_level5_acceptance_rejects_level_only_without_route_or_kill(self) -> None:
        result = evaluate_level5_acceptance(
            target_level_verified=True,
            return_to_avatar_step={"status": "failed", "detail_json": "{}"},
            equipped_gear=[{"slot": "body", "item_name": "an iron breastplate"}],
            commands=[{"command": "score", "response_excerpt": "Level 5"}],
            kill_count_delta=0,
            kill_xp_delta=0,
        )
        self.assertFalse(result["passed"])
        self.assertIn("southwest_southwest_return_to_avatar", result["failed_checks"])
        self.assertIn("kill_after_westward_entry", result["failed_checks"])



if __name__ == "__main__":
    unittest.main()
