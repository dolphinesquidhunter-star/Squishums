import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

from dod_bot_pkg.brain import BotBrain
from dod_bot_pkg.command_gate import CommandGate
from dod_bot_pkg.config import BotConfig
from dod_bot_pkg.crawler import MasterCrawler
from dod_bot_pkg.db import BotDatabase
from dod_bot_pkg.learning import LearningEngine
from dod_bot_pkg.hunting import HuntingManager
from dod_bot_pkg.mapper import WorldMapper
from dod_bot_pkg.survival import SurvivalPlanner


class FakeClock:
    def __init__(self, t: float = 1000.0) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t

    def advance(self, sec: float) -> None:
        self.t += sec


class TestEfficiencyPart1(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.clock = FakeClock()
        self.db = BotDatabase(Path(self.tmp.name) / "eff.db")

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def test_xp_per_minute_ranking_prefers_faster_zone_and_penalizes_repeat_kills(self) -> None:
        self.db.upsert_area("Slow Marsh", "{ 5 15} Author Slow Marsh", rec_min_level=5, rec_max_level=15)
        self.db.upsert_area("Fast Glade", "{ 5 15} Author Fast Glade", rec_min_level=5, rec_max_level=15)
        r_slow = self.db.upsert_room(2001, "Muddy Bog", "Slow Marsh", visited=True)
        r_fast = self.db.upsert_room(3001, "Sunny Glade", "Fast Glade", visited=True)
        self.db.update_character_vitals(char_name="Alden", class_name="Warrior", level=10, room_area="Slow Marsh", room_key=r_slow)

        # Slow Marsh gives slightly more XP per kill (1200 vs 1000),
        # but slower TTK + high travel & rest time -> lower XP/min.
        for _ in range(3):
            self.db.record_kill("a bog troll", r_slow, 2001, "Slow Marsh", xp_gained=1200, time_to_kill_sec=18.0, damage_taken=60)
            self.db.record_kill("a woodland sprite", r_fast, 3001, "Fast Glade", xp_gained=1000, time_to_kill_sec=3.0, damage_taken=10)

        self.db.record_perf_metric("travel", 30.0, area="Slow Marsh", command="north")
        self.db.record_perf_metric("rest", 30.0, area="Slow Marsh", command="rest")
        self.db.record_perf_metric("travel", 3.0, area="Fast Glade", command="east")
        self.db.record_perf_metric("rest", 3.0, area="Fast Glade", command="rest")

        le = LearningEngine(self.db, clock=self.clock)
        zone_ranks = le.rank_zones_by_xp_per_minute(player_level=10)
        self.assertEqual(zone_ranks[0]["area"], "Fast Glade")
        self.assertGreater(zone_ranks[0]["xp_per_minute"], zone_ranks[1]["xp_per_minute"])

        zc = le.choose_best_zone(current_area="Slow Marsh", candidate_areas=["Slow Marsh", "Fast Glade"], player_level=10)
        self.assertEqual(zc.recommended_area, "Fast Glade")
        self.assertTrue(zc.should_switch)

        # Repeat-kill penalty drops a penalized mob's rank below a clean alternative
        self.db.record_kill("a woodland sprite", r_fast, 3001, "Fast Glade", xp_gained=1000, time_to_kill_sec=3.0, damage_taken=10)
        self.db.record_kill("a woodland sprite", r_fast, 3001, "Fast Glade", xp_gained=200, time_to_kill_sec=3.0, damage_taken=10)
        self.db.record_kill("a crystal stag", r_fast, 3001, "Fast Glade", xp_gained=950, time_to_kill_sec=3.5, damage_taken=12)

        target_ranks = le.rank_targets_by_xp_per_minute(player_level=10)
        by_mob = {t["mob_name"]: t for t in target_ranks}
        self.assertTrue(by_mob["a woodland sprite"]["repeat_penalized"])
        self.assertFalse(by_mob["a crystal stag"]["repeat_penalized"])
        self.assertGreater(by_mob["a crystal stag"]["xp_per_minute"], by_mob["a woodland sprite"]["xp_per_minute"])

    def test_zero_or_unobserved_xp_does_not_create_false_repeat_penalty(self) -> None:
        room = self.db.upsert_room(4100, "Old Field", "Vale", visited=True)
        self.db.upsert_area("Vale", "{ 1 20} Author Vale", rec_min_level=1, rec_max_level=20)
        self.db.update_character_vitals(
            char_name="Alden",
            class_name="Warrior",
            level=10,
            room_area="Vale",
            room_key=room,
        )
        # One legacy zero/unobserved row must not dilute the positive XP average
        # or be mistaken for a repeat-kill XP penalty.
        self.db.record_kill("a delayed rat", room, 4100, "Vale", xp_gained=600, time_to_kill_sec=5.0)
        self.db.record_kill("a delayed rat", room, 4100, "Vale", xp_gained=0, time_to_kill_sec=5.0)
        # A mob explicitly observed to yield zero XP at this level is not a target.
        self.db.record_kill("a noxp wisp", room, 4100, "Vale", xp_gained=0, time_to_kill_sec=2.0)
        self.db.record_mob_zero_xp("a noxp wisp", 10)
        self.db.record_perf_metric("travel", 90.0, area="Vale", command="north")

        ranked = LearningEngine(self.db, clock=self.clock).rank_targets_by_xp_per_minute(player_level=10)
        by_mob = {row["mob_name"]: row for row in ranked}
        self.assertIn("a delayed rat", by_mob)
        self.assertEqual(by_mob["a delayed rat"]["raw_avg_xp"], 600.0)
        self.assertFalse(by_mob["a delayed rat"]["repeat_penalized"])
        self.assertEqual(by_mob["a delayed rat"]["travel_share_sec"], 30.0)
        self.assertNotIn("a noxp wisp", by_mob)

    def test_remort_class_resets_killring_zero_xp_and_flee_learning(self) -> None:
        async def transport(_cmd: str) -> list[str]:
            return []

        room = self.db.upsert_room(4310, "Class Memory Field", "Vale", visited=True)
        self.db.update_character_vitals(
            char_name="Alden", class_name="Warrior", level=10,
            room_area="Vale", room_key=room,
        )
        manager = HuntingManager(self.db, CommandGate(self.db, transport, clock=self.clock))
        manager.record_kill_in_ring("a test rat", level=10, xp_gained=900)
        manager.record_kill_in_ring("a test rat", level=10, xp_gained=900)
        self.assertEqual(manager.get_repeat_kill_count("a test rat"), 2)
        self.db.record_mob_zero_xp("a noxp wisp", 10)
        self.assertTrue(self.db.is_mob_zero_xp("a noxp wisp", 10))
        self.db.record_mob_flee_avoid("a dangerous brute", 10)
        self.assertTrue(self.db.is_mob_flee_avoided("a dangerous brute", 10))

        self.db.update_character_vitals(class_name="Ranger", level=1)
        self.assertEqual(manager.get_repeat_kill_count("a test rat"), 0)
        self.assertFalse(self.db.is_mob_zero_xp("a noxp wisp", 1))
        self.assertFalse(self.db.is_mob_flee_avoided("a dangerous brute", 1))
        manager.record_kill_in_ring("a test rat", level=1, xp_gained=100)
        self.db.record_mob_zero_xp("a noxp wisp", 1)
        self.db.record_mob_flee_avoid("a dangerous brute", 1)
        self.assertEqual(manager.get_repeat_kill_count("a test rat"), 1)

        self.db.update_character_vitals(class_name="Warrior", level=10)
        self.assertEqual(manager.get_repeat_kill_count("a test rat"), 2)
        self.assertTrue(self.db.is_mob_zero_xp("a noxp wisp", 10))
        self.assertTrue(self.db.is_mob_flee_avoided("a dangerous brute", 10))

    def test_remort_derived_learning_caches_are_class_scoped(self) -> None:
        self.db.update_character_vitals(char_name="Alden", class_name="Warrior", level=10)
        self.db.set_class_kv("bottleneck_levels", [10, 11])
        self.db.set_class_kv("top_time_sinks_actions", [{"action": "travel"}])
        self.db.update_character_vitals(char_name="Alden", class_name="Ranger", level=10)
        self.assertIsNone(self.db.get_class_kv("bottleneck_levels"))
        self.assertIsNone(self.db.get_class_kv("top_time_sinks_actions"))
        self.db.set_class_kv("bottleneck_levels", [1])
        self.db.update_character_vitals(char_name="Alden", class_name="Warrior", level=10)
        self.assertEqual(self.db.get_class_kv("bottleneck_levels"), [10, 11])
        self.assertEqual(self.db.get_class_kv("top_time_sinks_actions"), [{"action": "travel"}])

    def test_incomplete_class_xp_baseline_schema_fails_closed(self) -> None:
        self.db.update_character_vitals(char_name="Alden", class_name="Warrior", level=10)
        self.db.conn.execute("DROP TABLE mob_xp_baselines_by_character_class")
        self.db.conn.execute(
            """CREATE TABLE mob_xp_baselines_by_character_class (
                mob_name TEXT, char_key TEXT, class_key TEXT,
                player_level INTEGER, avg_xp REAL, samples INTEGER
            )"""
        )
        self.db.record_kill(
            "a schema-test rat", None, None, "Vale", xp_gained=900, time_to_kill_sec=10.0
        )
        self.assertIsNone(self.db.get_character_class_xp_baseline("a schema-test rat"))
        row = self.db.conn.execute(
            "SELECT COUNT(*) AS c FROM kill_history WHERE LOWER(mob_name)=LOWER('a schema-test rat')"
        ).fetchone()
        self.assertEqual(row["c"], 1)

    def test_hunting_xp_evaluation_uses_only_active_character_class_and_level(self) -> None:
        async def transport(_cmd: str) -> list[str]:
            return []

        room = self.db.upsert_room(4300, "XP Isolation Field", "Vale", visited=True)
        self.db.update_character_vitals(
            char_name="Alden", class_name="Warrior", level=10,
            room_area="Vale", room_key=room,
        )
        self.db.record_kill("a test rat", room, 4300, "Vale", xp_gained=900, time_to_kill_sec=10.0)
        manager = HuntingManager(self.db, CommandGate(self.db, transport, clock=self.clock))
        warrior_value = manager.evaluate_mob_value("a test rat")
        self.assertEqual(warrior_value["xp_source"], "measured")
        self.assertEqual(warrior_value["measured_xp_per_min"], 5400.0)
        self.assertEqual(self.db.count_character_class_kills(), 1)
        self.assertEqual(self.db.get_character_class_kill_counts()[0]["c"], 1)
        self.db.insert_farm_stat(
            mob_name="Ankheg", char_class="Warrior", char_level=10, kills=2,
            xp_gained=1400, duration_sec=60, hp_lost=50, heals_used=1,
        )
        self.assertEqual(len(self.db.get_farm_stats("Ankheg")), 1)

        # Same character, remorted into a new class at the same level.
        self.db.update_character_vitals(char_name="Alden", class_name="Ranger", level=10)
        self.assertEqual(self.db.count_character_class_kills(), 0)
        self.assertEqual(self.db.get_character_class_kill_counts(), [])
        self.assertEqual(self.db.get_farm_stats("Ankheg"), [])
        ranger_unmeasured = manager.evaluate_mob_value("a test rat")
        self.assertEqual(ranger_unmeasured["xp_source"], "untested")
        self.assertIsNone(ranger_unmeasured["measured_xp_per_min"])
        self.db.record_kill("a test rat", room, 4300, "Vale", xp_gained=100, time_to_kill_sec=10.0)
        ranger_value = manager.evaluate_mob_value("a test rat")
        self.assertEqual(ranger_value["xp_source"], "measured")
        self.assertEqual(ranger_value["measured_xp_per_min"], 600.0)
        self.assertEqual(self.db.count_character_class_kills(), 1)
        self.assertIsNone(ranger_value["estimated_xp_per_min"])

    def test_kill_xp_perf_and_zero_xp_memory_are_isolated_per_character(self) -> None:
        room = self.db.upsert_room(4200, "Character Test Field", "Vale", visited=True)
        self.db.upsert_area("Vale", "{ 1 20} Author Vale", rec_min_level=1, rec_max_level=20)
        self.db.update_character_vitals(
            char_name="Alden", class_name="Warrior", level=10,
            room_area="Vale", room_key=room,
        )
        self.db.record_kill("a test rat", room, 4200, "Vale", xp_gained=900, time_to_kill_sec=5.0)
        self.db.record_kill("a noxp wisp", room, 4200, "Vale", xp_gained=0, time_to_kill_sec=2.0)
        self.db.record_variety_cycle(
            target_mob="a test rat", baseline_xp=900, trigger_xp=100,
            mobs_killed_count=3, easy_mobs=["a field mouse"],
            post_test_xp=900, xp_recovered=True,
        )
        self.db.record_perf_metric("travel", 120.0, area="Vale", command="north")
        self.db.record_mob_zero_xp("a noxp wisp", 10)
        # Pre-class-attribution rows stay NULL and must not be claimed by the
        # currently active class after the migration.
        self.db.conn.execute(
            """INSERT INTO kill_history
               (ts, mob_name, room_key, room_vnum, area, xp_gained, time_to_kill_sec,
                damage_taken, mob_alignment, char_key, player_level, class_key)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)""",
            ("2026-12-30T00:00:00+00:00", "legacy classless rat", room, 4200,
             "Vale", 9999, 1.0, 0, None, "alden", 10),
        )
        self.db.conn.execute(
            """INSERT INTO perf_metrics
               (ts, metric_type, duration_sec, area, target, command, detail_json, char_key, class_key)
               VALUES (?, 'travel', 5000.0, 'Vale', NULL, 'legacy', '{}', 'alden', NULL)""",
            ("2026-12-30T00:00:00+00:00",),
        )
        self.db.conn.commit()
        self.db.set_kv("mob_align_deltas", {"a test rat": -15})

        self.db.switch_active_character_snapshot("Beryl")
        self.db.update_character_vitals(
            char_name="Beryl", class_name="Mage", level=10,
            room_area="Vale", room_key=room,
        )
        self.db.record_kill("a test rat", room, 4200, "Vale", xp_gained=100, time_to_kill_sec=5.0)
        self.db.record_perf_metric("travel", 5.0, area="Vale", command="east")
        self.assertFalse(self.db.is_mob_zero_xp("a noxp wisp", 10))
        le = LearningEngine(self.db, clock=self.clock)
        beryl_rank = {row["mob_name"]: row for row in le.rank_targets_by_xp_per_minute(player_level=10)}
        self.assertEqual(beryl_rank["a test rat"]["raw_avg_xp"], 100.0)
        beryl_zones = {row["area"]: row for row in le.rank_zones_by_xp_per_minute(player_level=10)}
        self.assertEqual(beryl_zones["Vale"]["raw_avg_xp"], 100.0)
        self.assertEqual(le._perf_totals_by_area()[0]["vale"], 5.0)
        self.assertEqual(self.db.get_top_time_sinks()[0]["total_sec"], 5.0)
        self.assertIsNone(self.db.get_kv("mob_align_deltas"))

        self.db.switch_active_character_snapshot("Alden")
        alden_rank = {row["mob_name"]: row for row in le.rank_targets_by_xp_per_minute(player_level=10)}
        self.assertEqual(alden_rank["a test rat"]["raw_avg_xp"], 900.0)
        self.assertEqual(alden_rank["a test rat"]["travel_share_sec"], 60.0)
        alden_zone = le.rank_zones_by_xp_per_minute(player_level=10)[0]
        self.assertEqual(alden_zone["raw_avg_xp"], 450.0)
        self.assertEqual(alden_zone["avg_ttk_sec"], 3.5)
        self.assertEqual(alden_zone["travel_share_sec"], 60.0)
        self.assertEqual(le._perf_totals_by_area()[0]["vale"], 120.0)
        self.assertEqual(self.db.get_top_time_sinks()[0]["total_sec"], 120.0)
        self.assertEqual(self.db.get_kv("mob_align_deltas"), {"a test rat": -15})
        self.assertTrue(self.db.is_mob_zero_xp("a noxp wisp", 10))

        # Same character after remort must not inherit first-class kill XP or travel costs.
        self.db.set_class_kv("variety_cycle_recommended_for", "a test rat")
        self.db.update_character_vitals(char_name="Alden", class_name="Ranger", level=10)
        self.assertIsNone(self.db.get_class_kv("variety_cycle_recommended_for"))
        ranger_cycles = self.db.conn.execute(
            "SELECT COUNT(*) AS n FROM variety_cycles WHERE char_key = 'alden' AND class_key = 'ranger'"
        ).fetchone()["n"]
        self.assertEqual(ranger_cycles, 0)
        warrior_cycles = self.db.conn.execute(
            "SELECT COUNT(*) AS n FROM variety_cycles WHERE char_key = 'alden' AND class_key = 'warrior'"
        ).fetchone()["n"]
        self.assertEqual(warrior_cycles, 1)
        self.db.set_class_kv("variety_cycle_recommended_for", "a ranger target")
        remort_rank = {row["mob_name"]: row for row in le.rank_targets_by_xp_per_minute(player_level=10)}
        self.assertEqual(remort_rank, {})
        self.assertEqual(le._perf_totals_by_area(), ({}, {}))
        self.assertEqual(self.db.get_top_time_sinks(), [])
        self.db.update_character_vitals(char_name="Alden", class_name="Warrior", level=10)
        self.assertEqual(self.db.get_class_kv("variety_cycle_recommended_for"), "a test rat")
        self.db.update_character_vitals(char_name="Alden", class_name="Ranger", level=10)
        self.assertEqual(self.db.get_class_kv("variety_cycle_recommended_for"), "a ranger target")

    def test_zone_quest_and_level_curve_learning_are_character_scoped(self) -> None:
        room = self.db.upsert_room(4300, "Progress Field", "Vale", visited=True)
        self.db.update_character_vitals(
            char_name="Alden", class_name="Warrior", level=10,
            room_area="Vale", room_key=room,
        )
        self.db.insert_combat_log(
            mob_name="a test rat", room_key=room, room_vnum=4300, area="Vale",
            actions=["slash"], damage_dealt_events=3, damage_taken=5,
            resource_type="m", resource_used=2, resource_gained=0,
            time_to_kill_sec=5.0, rounds=3, xp_gained=900, result="victory",
        )
        le = LearningEngine(self.db, clock=self.clock)
        le.refresh_zone_metrics()
        self.db.record_quest_completion_reward(
            quest_name="Alden quest", area="Vale", xp_gained=500, qp_gained=1,
            gold_gained=20, duration_sec=30.0,
        )
        self.db.upsert_level_xp_curve(
            level=10, xp_needed=10000, observed_xp_per_hour=216000.0,
            best_zone="Vale",
        )
        self.db.insert_learning_snapshot(
            area="Vale", xp_per_hour=216000.0, deaths=0, waste_events=0,
            practice_pct_avg=50.0, gear_score=100.0, trend=0.0,
        )

        self.db.switch_active_character_snapshot("Beryl")
        self.db.update_character_vitals(
            char_name="Beryl", class_name="Mage", level=10,
            room_area="Vale", room_key=room,
        )
        self.assertEqual(self.db.get_combat_logs(), [])
        self.assertEqual(self.db.get_quest_completion_logs(), [])
        self.assertEqual(self.db.get_zone_metrics(), [])
        self.assertEqual(self.db.get_level_xp_curve(), [])
        self.assertEqual(self.db.get_learning_snapshots(), [])

        self.db.insert_combat_log(
            mob_name="a test rat", room_key=room, room_vnum=4300, area="Vale",
            actions=["slash"], damage_dealt_events=1, damage_taken=2,
            resource_type="m", resource_used=1, resource_gained=0,
            time_to_kill_sec=10.0, rounds=5, xp_gained=100, result="victory",
        )
        le.refresh_zone_metrics()
        self.db.record_quest_completion_reward(
            quest_name="Beryl quest", area="Vale", xp_gained=100, qp_gained=1,
            gold_gained=2, duration_sec=60.0,
        )
        self.db.upsert_level_xp_curve(level=10, xp_needed=20000, observed_xp_per_hour=1000.0)
        self.assertEqual(len(self.db.get_quest_completion_logs()), 1)
        self.assertEqual(self.db.get_quest_completion_logs()[0]["quest_name"], "Beryl quest")
        self.assertEqual(self.db.get_level_xp_curve()[0]["xp_needed"], 20000)
        self.assertEqual(self.db.get_zone_metrics()[0]["total_xp"], 100)

        self.db.switch_active_character_snapshot("Alden")
        self.assertEqual(len(self.db.get_combat_logs()), 1)
        self.assertEqual(len(self.db.get_quest_completion_logs()), 1)
        self.assertEqual(self.db.get_quest_completion_logs()[0]["quest_name"], "Alden quest")
        self.assertEqual(self.db.get_zone_metrics()[0]["total_xp"], 900)
        self.assertEqual(self.db.get_level_xp_curve()[0]["xp_needed"], 10000)
        self.assertEqual(len(self.db.get_learning_snapshots()), 1)

        # A remort of the same character must not inherit the first class's
        # combat, quest, zone, level-curve, or learning-snapshot records.
        self.db.update_character_vitals(class_name="Ranger", level=1)
        self.assertEqual(self.db.get_combat_logs(), [])
        self.assertEqual(self.db.get_quest_completion_logs(), [])
        self.assertEqual(self.db.get_zone_metrics(), [])
        self.assertEqual(self.db.get_level_xp_curve(), [])
        self.assertEqual(self.db.get_learning_snapshots(), [])

    def test_no_delay_in_combat_or_prompt_wait_and_stops_score_look_polling(self) -> None:
        cfg = BotConfig(
            db_path=str(Path(self.tmp.name) / "brain_eff.db"),
            non_combat_min_delay=0.8,
            non_combat_max_delay=2.5,
        )
        brain = BotBrain(cfg, clock=self.clock)
        try:
            class FakeWriter:
                def is_closing(self) -> bool:
                    return False

                def write(self, data: bytes) -> None:
                    msg = json.loads(data.decode("utf-8"))
                    if "cmd" in msg:
                        # Immediately simulate MUD line + prompt arriving with zero sleep
                        self.clock_ref.advance(0.05)
                        brain.on_incoming_line("You strike the goblin!", "You strike the goblin!")
                        brain.on_incoming_line("<100hp 80m 100mv >", "<100hp 80m 100mv >", is_prompt_hint=True)

                async def drain(self) -> None:
                    return None

            writer = FakeWriter()
            writer.clock_ref = self.clock
            brain.writer = writer  # type: ignore[assignment]
            brain.kill_switch_active = False

            sleep_calls: list[float] = []

            async def fake_sleep(sec: float) -> None:
                sleep_calls.append(sec)
                self.clock.advance(sec)

            # In combat: zero sleep added even across multiple commands!
            brain.db.update_character_vitals(hp_cur=100, hp_max=100, mv_cur=100, mv_max=100, xp_cur=500, in_combat=1)
            with patch("dod_bot_pkg.brain.asyncio.sleep", side_effect=fake_sleep):
                asyncio.run(brain.gate.send("kill goblin", cooldown_key="c1"))
                asyncio.run(brain.gate.send("bash goblin", cooldown_key="c2"))
            self.assertEqual(sleep_calls, [])

            # Out of combat: first command has no preceding gap; second rapid command applies 0.8-2.5s jitter
            brain.db.update_character_vitals(in_combat=0)
            with patch("dod_bot_pkg.brain.asyncio.sleep", side_effect=fake_sleep):
                asyncio.run(brain.gate.send("north", cooldown_key="m1"))
                asyncio.run(brain.gate.send("east", cooldown_key="m2"))
            self.assertEqual(len(sleep_calls), 1)
            self.assertGreaterEqual(sleep_calls[0], 0.8)
            self.assertLessEqual(sleep_calls[0], 2.5)

            # cmd_latency recorded in perf_metrics
            lat_rows = brain.db.get_perf_metrics("cmd_latency")
            self.assertGreaterEqual(len(lat_rows), 4)

            # Prompt data already supplies vitals & known visited room -> skip score & look polling
            r_known = brain.db.upsert_room(1716, "Temple Square", "Midgaard", visited=True)
            brain.db.update_character_vitals(room_vnum=1716, room_key=r_known, hp_cur=100, hp_max=100, mv_cur=100, xp_cur=500)
            self.assertFalse(brain.should_poll_score())
            self.assertFalse(brain.should_poll_look())

            sent_mapper: list[str] = []

            async def mapper_tx(cmd: str) -> list[str]:
                sent_mapper.append(cmd)
                return []

            mgate = CommandGate(brain.db, mapper_tx, clock=self.clock)
            mapper = WorldMapper(brain.db, mgate, mirror_to_mudlet=False, clock=self.clock)
            res_key = asyncio.run(mapper.sync_current_room(skip_if_known=True))
            self.assertEqual(res_key, r_known)
            self.assertEqual(sent_mapper, [])
        finally:
            brain.db.close()

    def test_prioritised_crawl_runs_class_skills_first_and_restart_resumes(self) -> None:
        self.db.update_character_vitals(char_name="Aria", class_name="Mage", level=10)
        sent: list[str] = []

        async def transport(cmd: str) -> list[str]:
            sent.append(cmd)
            if cmd == "help class":
                return ["0 Mage  1 Cleric  2 Warrior"]
            if cmd == "slist Mage":
                return ["Spell 1: magic missile (95%) Skill 2: dagger (80%)"]
            if cmd.startswith("slist "):
                return ["You cannot view another class's skill list."]
            if cmd == "hlist 0 100":
                return [
                    "Help Topics in level range 0 to 10:",
                    "0 ARMOR",
                    "0 BLESS",
                    "0 'SANCTUARY'",
                    "3 pages found.",
                ]
            if cmd == "areas":
                return ["{ 1 10} Roysten Midgaard"]
            if cmd in ("deities", "quests", "clans"):
                return ["None listed"]
            if cmd == "socials":
                return ["smile wave"]
            return [f"Help for {cmd}"]

        gate = CommandGate(self.db, transport, clock=self.clock)
        crawler1 = MasterCrawler(self.db, gate, is_stopped=lambda: False)

        # Phase 1: Essential crawl runs class slist + essential helps BEFORE hlist / remaining classes
        asyncio.run(crawler1.run_essential_crawl())
        self.assertIn("slist Mage", sent)
        self.assertIn("help ARMOR" if "help ARMOR" in sent else "help 'MAGIC MISSILE'", sent)
        self.assertIn("help PRACTICE", sent)
        self.assertIn("help FLEE", sent)
        self.assertNotIn("hlist 0 100", sent)
        self.assertNotIn("slist Cleric", sent)
        self.assertTrue(crawler1.has_pending_background_crawl())

        # Phase 2: Partial background crawl during safe idle/rest, then simulate restart
        asyncio.run(crawler1.crawl_remaining_step(max_items=2))
        sent_before_restart = list(sent)

        # Fresh MasterCrawler instance on same persisted DB resumes cleanly without repeating earlier work
        gate2 = CommandGate(self.db, transport, clock=self.clock)
        crawler2 = MasterCrawler(self.db, gate2, is_stopped=lambda: False)
        self.assertTrue(crawler2.has_pending_background_crawl())
        asyncio.run(crawler2.run_remaining_crawl())
        self.assertFalse(crawler2.has_pending_background_crawl())

        # Previously crawled essential commands were NOT re-sent after restart
        self.assertEqual(sent.count("slist Mage"), 1)
        self.assertEqual(sent.count("help PRACTICE"), 1)
        self.assertEqual(sent.count("hlist 0 100"), 1)
        self.assertGreater(len(sent), len(sent_before_restart))

    def test_regen_room_from_help_partial_rest_and_top_time_sinks_in_30m_report(self) -> None:
        self.db.upsert_help_topic(
            primary_keyword="START",
            min_level=0,
            aliases=["START"],
            keywords_raw="START",
            body_plain="Newbies start in Hilorex.\nThe Magical Room southwest of Hilorex regenerates mana much faster.\n",
        )
        r_town = self.db.upsert_room(100, "Town Square", "Hilorex", visited=True)
        r_magic = self.db.upsert_room(101, "Magical Room", "Hilorex", visited=True)
        self.db.upsert_room_exit(from_room_key=r_town, direction="southwest", to_room_key=r_magic, to_vnum=101, verified=True)
        self.db.upsert_room_exit(from_room_key=r_magic, direction="northeast", to_room_key=r_town, to_vnum=100, verified=True)

        # Past combat logs show next goblin fight only takes ~30 HP & 20 mana
        for _ in range(3):
            self.db.insert_combat_log(
                mob_name="a goblin",
                room_key=r_town,
                room_vnum=100,
                area="Hilorex",
                actions=["cast 'magic missile' goblin"],
                damage_dealt_events=2,
                damage_taken=25,
                resource_type="m",
                resource_used=16,
                resource_gained=0,
                time_to_kill_sec=2.0,
                rounds=2,
                xp_gained=300,
                result="victory",
            )

        # At 45/100 HP & 30/100 mana -> needs >= 40 HP (40% of 100) and >= 25 mana -> no rest needed at 70/100 HP!
        self.db.update_character_vitals(
            char_name="Aria", class_name="Mage", level=8,
            hp_cur=25, hp_max=100, resource_type="m", resource_cur=10, resource_max=100,
            room_vnum=100, room_area="Hilorex", room_key=r_town,
        )

        sent: list[str] = []

        async def transport(cmd: str) -> list[str]:
            sent.append(cmd)
            if cmd == "rest":
                # Simulate fast mana tick reaching partial threshold (not 100%)
                self.clock.advance(2.0)
                self.db.update_character_vitals(hp_cur=48, resource_cur=32)
                return ["You sit down and rest."]
            if cmd == "stand":
                return ["You stand up."]
            return ["You move southwest.", "Magical Room", "[Exits: northeast]"]

        gate = CommandGate(self.db, transport, clock=self.clock)
        surv = SurvivalPlanner(self.db, gate, clock=self.clock)
        mapper = WorldMapper(self.db, gate, mirror_to_mudlet=False, clock=self.clock)
        mapper.current_room_key = r_town

        learned = surv.learn_regen_rooms_from_help()
        self.assertTrue(any(r["room_title"] == "Magical Room" for r in learned))

        rest_res = asyncio.run(surv.rest_for_next_fight(target_mob="a goblin", mapper=mapper))
        self.assertTrue(rest_res["rested"])
        self.assertEqual(rest_res["regen_room"], r_magic)
        self.assertIn("southwest", sent)
        self.assertIn("rest", sent)
        self.assertIn("stand", sent)
        # Stopped resting at 48/100 HP & 32/100 mana instead of waiting for 100%
        self.assertTrue(rest_res["ready_for_next_fight"])

        # Progress report lists top 3 time sinks & actions changed
        self.db.record_perf_metric("travel", 45.0, area="Hilorex", command="north")
        self.db.record_perf_metric("kill", 18.0, area="Hilorex", target="a goblin")
        self.db.record_perf_metric("idle_gap", 12.0, area="Hilorex")
        report_file = Path(self.tmp.name) / "progress_report.txt"
        le = LearningEngine(self.db, report_path=report_file, clock=self.clock, report_interval_sec=1800.0)
        self.clock.advance(1800.0)
        le.write_progress_report(task="hunting", reason="Efficiency check")
        text = report_file.read_text(encoding="utf-8")
        self.assertIn("Top 3 time sinks & actions taken:", text)
        self.assertIn("travel:", text)
        self.assertIn("Changed:", text)


if __name__ == "__main__":
    unittest.main()
