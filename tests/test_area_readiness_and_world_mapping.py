"""Tests for Feature Set A: Transient Move Failures, AreaReadinessManager Gates, Mortal no-%r Tracking & 10,000-Room Pathing."""

from __future__ import annotations

import tempfile
import time
import unittest
from pathlib import Path
from typing import Any

from dod_bot_pkg.area_readiness import AreaReadinessManager
from dod_bot_pkg.command_gate import (
    CommandGate,
    STRUCTURAL_MOVE_FAILURE_PATTERNS,
    TRANSIENT_MOVE_FAILURES,
)
from dod_bot_pkg.db import BotDatabase
from dod_bot_pkg.mapper import (
    WorldMapper,
    find_shortest_path,
    parse_where_area,
    synthetic_room_vnum,
)


class FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, sec: float) -> None:
        self.now += sec


class TestTransientVsStructuralMoveFailures(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = BotDatabase(Path(self.tmp.name) / "test.db")
        self.clock = FakeClock()

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    async def test_transient_failures_do_not_block_exits_and_allow_retry(self) -> None:
        rk = self.db.upsert_room(1730, "Temple Square", "Hilorex", visited=True)
        self.db.upsert_room_exit(rk, "north", verified=False)
        self.db.update_character_vitals(
            room_vnum=1730,
            room_title="Temple Square",
            room_area="Hilorex",
            room_key=rk,
            hp_cur=50,
            mv_cur=0,
        )

        responses: list[list[str]] = [
            ["You are too exhausted."],
            ["You must be standing."],
            ["Nah... You feel too relaxed..."],
            ["Northern Courtyard", "A bright square.", "[Exits: south]"],
        ]

        async def transport(cmd: str) -> list[str]:
            return responses.pop(0)

        gate = CommandGate(self.db, transport, clock=self.clock)

        for idx in range(3):
            res = await gate.send("north", respect_cooldown=False)
            self.assertEqual(res.outcome, "failed")
            ex = self.db.get_room_exit(rk, "north")
            assert ex is not None
            self.assertIsNone(ex["blocked_reason"], f"Transient failure #{idx} set blocked_reason!")
            # Advance clock past 30s window and tweak state slightly so repeat rule permits retry
            self.clock.advance(35.0)

        self.db.update_character_vitals(mv_cur=100)
        ok_res = await gate.send("north", respect_cooldown=False)
        self.assertEqual(ok_res.outcome, "ok")
        ex_final = self.db.get_room_exit(rk, "north")
        assert ex_final is not None
        self.assertIsNone(ex_final["blocked_reason"])

    async def test_structural_failures_set_blocked_reason(self) -> None:
        rk = self.db.upsert_room(2000, "Dock", "Harbor", visited=True)
        for d in ("north", "east", "south"):
            self.db.upsert_room_exit(rk, d, verified=False)
        self.db.update_character_vitals(room_vnum=2000, room_key=rk, hp_cur=100, mv_cur=100)

        mapping = {
            "north": ["Alas, you cannot go that way."],
            "east": ["The gate is locked."],
            "south": ["You need a boat to go there."],
        }

        async def transport(cmd: str) -> list[str]:
            return mapping.get(cmd, ["Ok."])

        gate = CommandGate(self.db, transport, clock=self.clock)

        for direction in ("north", "east", "south"):
            res = await gate.send(direction, respect_cooldown=False)
            self.assertEqual(res.outcome, "refused_move")
            ex = self.db.get_room_exit(rk, direction)
            assert ex is not None
            self.assertIsNotNone(ex["blocked_reason"])

        self.assertIn("You are too exhausted", TRANSIENT_MOVE_FAILURES)
        self.assertIn("need a boat", STRUCTURAL_MOVE_FAILURE_PATTERNS)


class TestAreaReadinessGatesAndFrontiers(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = BotDatabase(Path(self.tmp.name) / "test.db")
        self.mgr = AreaReadinessManager(self.db, ankheg_min_level=25, bp_safety_buffer=15)

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def _setup_equipped_lv12_cleric(self) -> None:
        self.db.update_character_vitals(
            char_name="Vera",
            class_name="Cleric",
            race="Human",
            level=12,
            hp_cur=180,
            hp_max=180,
            mv_cur=120,
            mv_max=120,
            resource_type="mana",
            resource_cur=150,
            resource_max=150,
            alignment=500,
        )
        self.db.upsert_skill("Cleric", "Spell", 5, "cure serious", 85)
        self.db.upsert_skill("Cleric", "Spell", 10, "word of recall", 80)
        self.db.upsert_character_skill(
            char_name="Vera", class_name="Cleric", skill_type="Spell",
            skill_name="cure serious", unlocked_level=5, current_pct=85, adept_pct=85, category="survival",
        )
        self.db.upsert_character_skill(
            char_name="Vera", class_name="Cleric", skill_type="Spell",
            skill_name="word of recall", unlocked_level=10, current_pct=80, adept_pct=80, category="survival",
        )
        for slot, name in (
            ("wield", "a silver mace"),
            ("body", "chain mail"),
            ("head", "iron helm"),
            ("shield", "oak shield"),
            ("arms", "iron vambraces"),
        ):
            self.db.upsert_equipped_gear(
                slot=slot, item_key=None, item_name=name, keyword=name.split()[-1], score=10.0
            )

    def test_four_readiness_gates_and_recommended_actions(self) -> None:
        self.db.upsert_area("High Peak", "High Peak 20-30", rec_min_level=20, rec_max_level=30, avg_mob_level=25)
        self.db.upsert_area("Green Valley", "Green Valley 12-16", rec_min_level=12, rec_max_level=16, avg_mob_level=13)
        self.db.upsert_area("Newbie Meadow", "Newbie Meadow 2-5", rec_min_level=2, rec_max_level=5, avg_mob_level=3)

        # Gate 1: unsafe (too high level for Lv 12)
        self._setup_equipped_lv12_cleric()
        rep_high = self.mgr.evaluate_area_for_mapping("High Peak")
        self.assertFalse(rep_high.safe)
        self.assertFalse(rep_high.ready)
        self.assertEqual(rep_high.recommended_action, "avoid_unsafe")

        # Gate 1: Ankheg gated below 25
        rep_ank = self.mgr.evaluate_area_for_mapping("Ankheg Nest")
        self.assertFalse(rep_ank.safe)
        self.assertEqual(rep_ank.recommended_action, "avoid_unsafe")

        # Gate 2: missing weapon / core armor -> gear_up
        self.db.conn.execute("DELETE FROM equipped_gear WHERE slot = 'wield'")
        self.db.conn.commit()
        rep_gear = self.mgr.evaluate_area_for_mapping("Green Valley")
        self.assertTrue(rep_gear.safe)
        self.assertFalse(rep_gear.equipped_ok)
        self.assertEqual(rep_gear.recommended_action, "gear_up")

        # Restore gear; Gate 3: missing recall in Lv>=10 area -> restock_heals
        self._setup_equipped_lv12_cleric()
        self.db.conn.execute("DELETE FROM skills WHERE LOWER(name) = 'word of recall'")
        self.db.conn.execute("DELETE FROM character_skills WHERE LOWER(skill_name) = 'word of recall'")
        self.db.conn.commit()
        rep_recall = self.mgr.evaluate_area_for_mapping("Green Valley")
        self.assertTrue(rep_recall.safe)
        self.assertTrue(rep_recall.equipped_ok)
        self.assertFalse(rep_recall.heals_ok)
        self.assertEqual(rep_recall.recommended_action, "restock_heals")

        # Restore recall spell, drop HP < 70% -> cast_heal
        self._setup_equipped_lv12_cleric()
        self.db.update_character_vitals(hp_cur=90, hp_max=180)
        rep_hp = self.mgr.evaluate_area_for_mapping("Green Valley")
        self.assertTrue(rep_hp.safe)
        self.assertTrue(rep_hp.equipped_ok)
        self.assertTrue(rep_hp.heals_ok)
        self.assertFalse(rep_hp.resources_ok)
        self.assertEqual(rep_hp.recommended_action, "cast_heal")

        # Drop MV < 25 with full HP -> rest
        self.db.update_character_vitals(hp_cur=180, hp_max=180, mv_cur=10)
        rep_mv = self.mgr.evaluate_area_for_mapping("Green Valley")
        self.assertFalse(rep_mv.resources_ok)
        self.assertEqual(rep_mv.recommended_action, "rest")

        # Vampire low BP -> refill_bp
        self.db.update_character_vitals(
            class_name="Vampire",
            hp_cur=180,
            hp_max=180,
            mv_cur=100,
            resource_type="bp",
            resource_cur=20,
            resource_max=100,
        )
        self.db.upsert_consumable(
            item_key="potion:heal",
            item_name="a potion of healing",
            keyword="healing",
            item_type="potion",
            role="heal",
            count=4,
            identified=True,
        )
        self.db.upsert_consumable(
            item_key="scroll:recall",
            item_name="a scroll of recall",
            keyword="recall",
            item_type="scroll",
            role="recall",
            count=2,
            identified=True,
        )
        rep_bp = self.mgr.evaluate_area_for_mapping("Green Valley")
        self.assertFalse(rep_bp.resources_ok)
        self.assertEqual(rep_bp.recommended_action, "refill_bp")

        # Healthy cleric -> ready / proceed
        self._setup_equipped_lv12_cleric()
        rep_ok = self.mgr.evaluate_area_for_mapping("Green Valley")
        self.assertTrue(rep_ok.ready)
        self.assertEqual(rep_ok.recommended_action, "proceed")

    def test_unknown_max_hp_always_blocks_continuous_leveling(self) -> None:
        self._setup_equipped_lv12_cleric()

        # No combat telemetry: a positive current HP value must not be treated
        # as a safe two-pull reserve when the prompt omits maximum HP.
        for hp_cur in (1, 50):
            self.db.update_character_vitals(hp_cur=hp_cur, hp_max=None, mv_cur=120, resource_cur=150)
            result = self.mgr.evaluate_resources_to_continue_leveling("Green Valley", "valley wolf")
            self.assertFalse(result["continue"], f"unexpected continuation at {hp_cur} HP")
            self.assertEqual(result["recommended_action"], "alert_prompt_max_hp")
            self.assertIn("hp_unknown", result["reasons"])

        # Even clean combat telemetry cannot compensate for an unknown max HP.
        self.db.update_character_vitals(hp_cur=100, hp_max=None, mv_cur=120, resource_cur=150)
        self.db.insert_combat_log(
            mob_name="valley wolf",
            room_key="10::Trail::Green Valley",
            room_vnum=10,
            area="Green Valley",
            actions=["kill wolf"],
            damage_dealt_events=2,
            damage_taken=20,
            resource_type="mana",
            resource_used=10,
            resource_gained=0,
            time_to_kill_sec=4.0,
            rounds=2,
            xp_gained=200,
            result="victory",
        )
        result_with_telemetry = self.mgr.evaluate_resources_to_continue_leveling("Green Valley", "valley wolf")
        self.assertFalse(result_with_telemetry["continue"])
        self.assertEqual(result_with_telemetry["recommended_action"], "alert_prompt_max_hp")
        self.assertIn("hp_unknown", result_with_telemetry["reasons"])

        # With known max HP and no telemetry, the conservative estimate remains usable.
        self.db.update_character_vitals(hp_cur=180, hp_max=180, mv_cur=120, resource_cur=150)
        result_known_max = self.mgr.evaluate_resources_to_continue_leveling("Green Valley", "unseen wolf")
        self.assertTrue(result_known_max["continue"])
        self.assertEqual(result_known_max["recommended_action"], "continue")

    def test_area_entry_readiness_requests_missing_hp_telemetry(self) -> None:
        self._setup_equipped_lv12_cleric()
        self.db.upsert_area(
            "Green Valley", "Green Valley 10-15",
            rec_min_level=10, rec_max_level=15, avg_mob_level=12,
        )

        for missing_hp in (
            {"hp_cur": 180, "hp_max": 0},
            {"hp_cur": None, "hp_max": 180},
        ):
            with self.subTest(missing_hp=missing_hp):
                self.db.update_character_vitals(**missing_hp, mv_cur=120)
                report = self.mgr.evaluate_area_for_mapping("Green Valley")
                self.assertTrue(report.safe)
                self.assertFalse(report.resources_ok)
                self.assertFalse(report.ready)
                self.assertIn("hp_unknown", report.reasons)
                self.assertEqual(report.recommended_action, "alert_prompt_max_hp")

    def test_area_resource_readiness_ignores_other_character_telemetry(self) -> None:
        self.db.update_character_vitals(
            char_name="Vera", class_name="Cleric", level=12,
            hp_cur=180, hp_max=180, mv_cur=120, mv_max=120,
            resource_type="mana", resource_cur=150, resource_max=150,
            room_area="Green Valley",
        )
        before = self.mgr.evaluate_resources_to_continue_leveling(area_name="Green Valley")

        self.db.switch_active_character_snapshot("Other")
        self.db.update_character_vitals(
            char_name="Other", class_name="Mage", level=30,
            hp_cur=300, hp_max=300, mv_cur=120, mv_max=120,
            resource_type="mana", resource_cur=300, resource_max=300,
            room_area="Green Valley",
        )
        self.db.record_mob_encounter(
            mob_name="a brutal giant", outcome="victory", player_level=30,
            damage_taken=120, max_burst=120, clean_damage_taken=120,
            clean_max_burst=120, measurement_confidence="clean", area="Green Valley",
        )
        self.db.insert_combat_log(
            mob_name="a brutal giant", room_key=None, room_vnum=None, area="Green Valley",
            actions=["kill giant"], damage_dealt_events=1, damage_taken=120,
            resource_type="mana", resource_used=70, resource_gained=0,
            time_to_kill_sec=10.0, rounds=4, xp_gained=900, result="victory",
        )

        self.db.switch_active_character_snapshot("Vera")
        self.db.update_character_vitals(
            char_name="Vera", class_name="Cleric", level=12,
            hp_cur=180, hp_max=180, mv_cur=120, mv_max=120,
            resource_type="mana", resource_cur=150, resource_max=150,
            room_area="Green Valley",
        )
        after = self.mgr.evaluate_resources_to_continue_leveling(area_name="Green Valley")
        self.assertEqual(after["telemetry_source"], "none")
        self.assertEqual(after["clean_damage_samples"], 0)
        self.assertEqual(after["avg_dmg"], before["avg_dmg"])
        self.assertEqual(after["max_dmg"], before["max_dmg"])
        self.assertEqual(after["avg_res"], before["avg_res"])

    def test_evaluate_resources_to_continue_leveling_two_pull_math(self) -> None:
        self._setup_equipped_lv12_cleric()
        for _ in range(4):
            self.db.insert_combat_log(
                mob_name="valley wolf",
                room_key="10::Trail::Green Valley",
                room_vnum=10,
                area="Green Valley",
                actions=["kill wolf"],
                damage_dealt_events=2,
                damage_taken=45,
                resource_type="mana",
                resource_used=30,
                resource_gained=0,
                time_to_kill_sec=4.0,
                rounds=2,
                xp_gained=200,
                result="victory",
            )

        # Sufficient for >=2 pulls (needed HP ~ 112, mana >= 60)
        ok_res = self.mgr.evaluate_resources_to_continue_leveling("Green Valley", "valley wolf")
        self.assertTrue(ok_res["continue"])
        self.assertEqual(ok_res["recommended_action"], "continue")

        # Drop HP to 70 (< 2-pull threshold) -> recommends cast_heal
        self.db.update_character_vitals(hp_cur=70, hp_max=180, resource_cur=120)
        low_hp_res = self.mgr.evaluate_resources_to_continue_leveling("Green Valley", "valley wolf")
        self.assertFalse(low_hp_res["continue"])
        self.assertEqual(low_hp_res["recommended_action"], "cast_heal")

        # Drop mana below 2*30 = 60 -> recommends rest
        self.db.update_character_vitals(hp_cur=180, hp_max=180, resource_cur=25)
        low_mana_res = self.mgr.evaluate_resources_to_continue_leveling("Green Valley", "valley wolf")
        self.assertFalse(low_mana_res["continue"])
        self.assertEqual(low_mana_res["recommended_action"], "rest")

    def test_pick_next_area_frontier_skips_unready_areas(self) -> None:
        self._setup_equipped_lv12_cleric()
        self.db.upsert_area("Hilorex", "Hilorex 1-5", rec_min_level=1, rec_max_level=5, avg_mob_level=2)
        self.db.upsert_area("Deadly Abyss", "Deadly Abyss 50-60", rec_min_level=50, rec_max_level=60, avg_mob_level=55)
        self.db.upsert_area("Green Valley", "Green Valley 10-15", rec_min_level=10, rec_max_level=15, avg_mob_level=12)

        r_hub = self.db.upsert_room(1730, "Temple", "Hilorex", visited=True)
        r_bad = self.db.upsert_room(9000, "Abyss Edge", "Deadly Abyss", visited=True)
        r_good = self.db.upsert_room(3001, "Valley Gate", "Green Valley", visited=True)
        self.db.upsert_room_exit(r_hub, "north", to_room_key=r_bad, to_vnum=9000, verified=True)
        self.db.upsert_room_exit(r_hub, "east", to_room_key=r_good, to_vnum=3001, verified=True)
        # Frontiers
        self.db.upsert_room_exit(r_bad, "north", verified=False)
        self.db.upsert_room_exit(r_good, "east", verified=False)

        self.db.update_character_vitals(room_vnum=1730, room_key=r_hub, room_area="Hilorex")
        frontier = self.mgr.pick_next_area_frontier()
        self.assertIsNotNone(frontier)
        assert frontier is not None
        self.assertEqual(frontier["area"], "Green Valley")
        self.assertEqual(frontier["direction"], "east")
        self.assertEqual(frontier["path"], [("east", r_good)])


class TestMortalSyntheticMappingAndScalePerformance(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = BotDatabase(Path(self.tmp.name) / "test.db")
        self.clock = FakeClock()

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    async def test_mortal_no_vnum_synthetic_tracking_where_and_desync(self) -> None:
        self.db.update_character_vitals(
            char_name="MortalHero",
            class_name="Warrior",
            level=5,
            hp_cur=80,
            hp_max=80,
            mv_cur=80,
            prompt_has_vnum=0,
        )
        # First verify area resolution ignores `where` when NOT in command_registry
        cmds_sent: list[str] = []
        step_responses: dict[str, list[str]] = {
            "look": [
                "Town Fountain",
                "Clear water sparkles in the stone basin.",
                "[Exits: north]",
            ],
            "north": [
                "Dusty Lane",
                "A quiet cobblestone lane.",
                "[Exits: south east]",
            ],
            "where": [
                "Players near you in Sunvale:",
                "MortalHero    Dusty Lane",
            ],
        }

        async def transport(cmd: str) -> list[str]:
            cmds_sent.append(cmd)
            return list(step_responses.get(cmd, ["Ok."]))

        gate = CommandGate(self.db, transport, clock=self.clock)
        mapper = WorldMapper(self.db, gate, mirror_to_mudlet=False, clock=self.clock)

        rk0 = await mapper.sync_current_room(current_area="Unknown Area")
        self.assertIsNotNone(rk0)
        self.assertNotIn("where", cmds_sent)
        r0 = self.db.get_room(rk0)
        assert r0 is not None
        self.assertEqual(r0["is_synthetic_vnum"], 1)
        self.assertEqual(r0["vnum"], synthetic_room_vnum("Unknown Area", "Town Fountain", "[Exits: north]"))

        # Now mark `where` verified in command_registry and move north -> should query `where` and resolve Sunvale
        self.db.upsert_command_registry(command_name="where", help_verified=True)
        ok, rk1 = await mapper.step_move("north")
        self.assertTrue(ok)
        self.assertIn("where", cmds_sent)
        r1 = self.db.get_room(rk1)
        assert r1 is not None
        self.assertEqual(r1["area"], "Sunvale")
        self.assertEqual(r1["is_synthetic_vnum"], 1)

        # Simulate desync in mortal mode: expect rk0 ("Town Fountain", "[Exits: north]") on south,
        # but server returns a different room ("Hidden Cellar", "[Exits: up]") -> triggers re-look & clears stack
        mapper.backtrack_stack = [rk0]
        step_responses["south"] = [
            "Hidden Cellar",
            "Cold damp stone.",
            "[Exits: up]",
        ]
        step_responses["look"] = [
            "Hidden Cellar",
            "Cold damp stone.",
            "[Exits: up]",
        ]
        ok_desync, synced_key = await mapper.step_move("south", expected_to_key=rk0)
        self.assertFalse(ok_desync)
        self.assertEqual(mapper.backtrack_stack, [])
        self.assertIsNotNone(synced_key)
        self.assertEqual(self.db.get_room(synced_key)["title"], "Hidden Cellar")

        # Verify parse_where_area helper directly
        self.assertEqual(parse_where_area(["Players in Old Keep:", "You   Hall"], self.db), "Old Keep")

    def test_find_shortest_path_10000_rooms_fast_via_cached_adjacency(self) -> None:
        # Bulk insert 10,000 rooms + chain/grid edges cleanly to verify <0.2s per path lookup
        cur = self.db.conn
        rooms_data = [
            (
                f"{i}::Room {i}::BigWorld",
                i,
                f"Room {i}",
                "BigWorld",
                "desc",
                "[Exits: east south]",
                1,
                "2026-01-01T00:00:00Z",
                "2026-01-01T00:00:00Z",
            )
            for i in range(1, 10001)
        ]
        cur.executemany(
            """
            INSERT INTO rooms (room_key, vnum, title, area, description, exits_raw, visited, first_seen, last_seen)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            rooms_data,
        )
        edges_data = []
        for i in range(1, 10000):
            edges_data.append(
                (f"{i}::Room {i}::BigWorld", "east", f"{i+1}::Room {i+1}::BigWorld", i + 1, 1)
            )
            if i + 100 <= 10000:
                edges_data.append(
                    (f"{i}::Room {i}::BigWorld", "south", f"{i+100}::Room {i+100}::BigWorld", i + 100, 1)
                )
        cur.executemany(
            """
            INSERT INTO room_exits (from_room_key, direction, to_room_key, to_vnum, verified)
            VALUES (?, ?, ?, ?, ?)
            """,
            edges_data,
        )
        cur.commit()
        self.db.invalidate_edges_cache()

        start = "1::Room 1::BigWorld"
        goal = "9999::Room 9999::BigWorld"
        # Warm cache
        p1 = find_shortest_path(self.db, start, goal)
        self.assertIsNotNone(p1)
        assert p1 is not None
        self.assertEqual(p1[-1][1], goal)

        # Cached queries should be well under 0.2s each
        t0 = time.perf_counter()
        for _ in range(5):
            p = find_shortest_path(self.db, start, goal)
            self.assertIsNotNone(p)
        per_call = (time.perf_counter() - t0) / 5.0
        self.assertLess(per_call, 0.2)


if __name__ == "__main__":
    unittest.main()
