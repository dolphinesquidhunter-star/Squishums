"""Tests for SelfImprover closed-loop experimentation, adaptive params, and blocked-goal rechecking."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from typing import Any

from dod_bot_pkg.bosses import BossEngine
from dod_bot_pkg.catalogue import CatalogueManager
from dod_bot_pkg.combat import CombatEngine
from dod_bot_pkg.command_gate import CommandGate
from dod_bot_pkg.db import BotDatabase
from dod_bot_pkg.equipment import EquipmentManager
from dod_bot_pkg.learning import LearningEngine
from dod_bot_pkg.quests import QuestManager
from dod_bot_pkg.run_analyzer import PERMANENT_TABLES, RunAnalyzer
from dod_bot_pkg.self_improver import SelfImprover
from dod_bot_pkg.skills import SkillsManager
from dod_bot_pkg.survival import SurvivalPlanner


class FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, sec: float) -> None:
        self.now += sec


class TestSelfImprover(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "test.db"
        self.db = BotDatabase(self.db_path)
        self.clock = FakeClock()

        async def _noop_send(cmd: str) -> list[str]:
            return []

        self.gate = CommandGate(
            db=self.db,
            transport_send=_noop_send,
            is_stopped=lambda: False,
            clock=self.clock,
        )
        self.run_analyzer = RunAnalyzer(db=self.db, clock=self.clock)
        self.survival = SurvivalPlanner(
            db=self.db, gate=self.gate, clock=self.clock, run_analyzer=self.run_analyzer
        )
        self.catalogue = CatalogueManager(
            db=self.db, gate=self.gate, survival=self.survival, clock=self.clock
        )
        self.equipment = EquipmentManager(
            db=self.db,
            gate=self.gate,
            survival=self.survival,
            catalogue=self.catalogue,
            clock=self.clock,
        )
        self.skills = SkillsManager(db=self.db, gate=self.gate, survival=self.survival)
        self.bosses = BossEngine(
            db=self.db,
            gate=self.gate,
            survival=self.survival,
            skills=self.skills,
            clock=self.clock,
            run_analyzer=self.run_analyzer,
        )
        self.combat = CombatEngine(
            db=self.db,
            gate=self.gate,
            survival=self.survival,
            catalogue=self.catalogue,
            clock=self.clock,
            bosses=self.bosses,
            run_analyzer=self.run_analyzer,
        )
        self.quests = QuestManager(
            db=self.db,
            gate=self.gate,
            survival=self.survival,
            catalogue=self.catalogue,
        )
        self.improver = SelfImprover(
            db=self.db,
            equipment=self.equipment,
            survival=self.survival,
            combat=self.combat,
            bosses=self.bosses,
            quests=self.quests,
            run_analyzer=self.run_analyzer,
            catalogue=self.catalogue,
            clock=self.clock,
            default_target_samples=5,
        )
        self.learning = LearningEngine(
            db=self.db,
            equipment=self.equipment,
            bosses=self.bosses,
            self_improver=self.improver,
            clock=self.clock,
        )

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def _seed_combats(
        self,
        count: int,
        *,
        mob_name: str = "a goblin",
        area: str = "Goblin Cave",
        damage_taken: int = 12,
        ttk: float = 8.0,
        xp_gained: int = 120,
        resource_used: int = 5,
        result: str = "victory",
    ) -> None:
        for _ in range(count):
            self.db.insert_combat_log(
                mob_name=mob_name,
                room_key="vnum:100",
                room_vnum=100,
                area=area,
                actions=["kill"],
                damage_dealt_events=3,
                damage_taken=damage_taken,
                resource_type="mana",
                resource_used=resource_used,
                resource_gained=0,
                time_to_kill_sec=ttk,
                rounds=3,
                xp_gained=xp_gained,
                result=result,
            )

    def test_seeded_process_lessons_and_permanent_table_protection(self) -> None:
        lessons = self.db.get_process_lessons()
        keys = {l["lesson_key"] for l in lessons}
        self.assertTrue(
            {
                "mortal_prompt_tokens",
                "alignment_bounds_and_zap_guard",
                "starter_hilorex_chest_gurg_sequence",
                "nestor_identify_and_recall_books",
                "ankheg_hazard_gate",
                "bp_zero_fatal_guard",
            }.issubset(keys)
        )
        for tbl in ("adaptive_params", "strategy_experiments", "process_lessons"):
            self.assertIn(tbl, PERMANENT_TABLES)

        self.db.upsert_adaptive_params("global", rest_hp_mult=1.25)
        self.db.insert_strategy_experiment(
            domain="combat_survival",
            scope="global",
            hypothesis="test_keep",
            param_key="rest_hp_mult",
            old_value=1.4,
            new_value=1.25,
            baseline_metric=100.0,
            baseline_samples=5,
            status="kept",
        )
        self.run_analyzer.prune_transient_logs({"raw_logs": 1, "combat_logs": 1})
        self.assertIsNotNone(self.db.get_adaptive_params("global"))
        self.assertEqual(len(self.db.get_strategy_experiments()), 1)
        self.assertGreaterEqual(len(self.db.get_process_lessons()), 6)

    def test_1_high_rest_sink_experiment_kept_and_lesson_recorded(self) -> None:
        self.db.update_character_vitals(
            char_name="Kael",
            class_name="Warrior",
            level=12,
            hp_cur=140,
            hp_max=150,
            room_area="Goblin Cave",
        )
        # 10 comfortable fights + heavy rest perf_metrics sink (rest is #1 sink)
        self._seed_combats(10, damage_taken=20, ttk=8.0, xp_gained=120, result="victory")
        for _ in range(6):
            self.db.record_perf_metric("rest", 30.0, area="Goblin Cave")

        r1 = self.improver.review_and_refine()
        self.assertEqual(len(r1["started"]), 1)
        exp = r1["started"][0]
        self.assertEqual(exp["domain"], "combat_survival")
        self.assertEqual(exp["hypothesis"], "lower_rest_hp_mult")
        self.assertEqual(exp["param_key"], "rest_hp_mult")
        self.assertLess(exp["new_value"], exp["old_value"])

        # Verify SurvivalPlanner immediately respects new adaptive rest_hp_mult
        rest_plan = self.survival.compute_rest_threshold(target_mob="a goblin")
        # avg_dmg=20 * 1.25 = 25 (clamped >= 40% of 150 = 60, whereas 1.4 would also be <=60; test higher avg_dmg too)
        self.assertIn("target_hp", rest_plan)
        ad_now = self.db.get_adaptive_params(self.db.get_character_class_scope_key("global"))
        self.assertAlmostEqual(float(ad_now["rest_hp_mult"]), 1.25, places=3)

        # Simulate 5 trial victories with dramatically reduced rest overhead -> improved XP/min
        self._seed_combats(5, damage_taken=20, ttk=7.0, xp_gained=150, result="victory")
        self.db.record_perf_metric("rest", 5.0, area="Goblin Cave")

        r2 = self.improver.review_and_refine()
        kept_evals = [e for e in r2["evaluated"] if e["decision"] == "kept"]
        self.assertEqual(len(kept_evals), 1)
        self.assertEqual(kept_evals[0]["hypothesis"], "lower_rest_hp_mult")

        stored_exp = self.db.get_strategy_experiments(status="kept")
        self.assertEqual(len(stored_exp), 1)
        self.assertGreater(float(stored_exp[0]["trial_metric"]), float(stored_exp[0]["baseline_metric"]))

        lesson = self.db.get_process_lesson_by_key("exp:combat_survival:lower_rest_hp_mult:character_class:kael:warrior|global")
        self.assertIsNotNone(lesson)
        self.assertEqual(int(lesson["wins"]), 1)
        self.assertGreater(float(lesson["confidence"]), 0.60)

        # Verify reports render experiments and lessons cleanly
        krep = self.learning.build_knowledge_report_text()
        self.assertIn("Strategy Experiments", krep)
        self.assertIn("lower_rest_hp_mult", krep)

    def test_self_improver_experiments_and_telemetry_do_not_cross_remort(self) -> None:
        self.db.update_character_vitals(
            char_name="Kael", class_name="Warrior", level=12,
            hp_cur=140, hp_max=150, room_area="Goblin Cave",
        )
        self._seed_combats(10, damage_taken=20, ttk=8.0, xp_gained=120, result="victory")
        for _ in range(6):
            self.db.record_perf_metric("rest", 30.0, area="Goblin Cave")
        warrior = self.improver.review_and_refine()
        self.assertEqual(len(warrior["started"]), 1)
        warrior_scope = self.db.get_character_class_scope_key("global")
        self.assertEqual(warrior["storage_scope"], warrior_scope)
        self.assertEqual(len(self.improver._query_combat_logs(scope=warrior_scope)), 10)

        self.db.update_character_vitals(class_name="Ranger", level=12)
        ranger_scope = self.db.get_character_class_scope_key("global")
        self.assertNotEqual(warrior_scope, ranger_scope)
        self.assertEqual(self.improver._query_combat_logs(scope=ranger_scope), [])
        self.assertEqual(self.improver._query_rest_duration(), 0.0)
        ranger = self.improver.review_and_refine()
        self.assertEqual(ranger["started"], [])
        self.assertEqual(ranger["window"]["samples"], 0)
        self.assertIsNone(self.db.get_adaptive_params(ranger_scope))
        self.assertAlmostEqual(
            self.db.get_merged_adaptive_params(class_name="Ranger")["rest_hp_mult"],
            1.4,
            places=3,
        )

    def test_2_aggressive_regression_reverted_restored_and_put_on_cooldown(self) -> None:
        self.db.update_character_vitals(
            char_name="Kael",
            class_name="Warrior",
            level=12,
            hp_cur=150,
            hp_max=150,
            room_area="Goblin Cave",
        )
        self.db.upsert_help_topic(
            primary_keyword="style",
            min_level=0,
            aliases=["style"],
            keywords_raw="style",
            body_raw_ansi="Styles:\naggressive - high damage\ndefensive - safer\nstandard - balanced",
            body_plain="Styles:\naggressive - high damage\ndefensive - safer\nstandard - balanced",
        )
        # No rest sink, comfortable fights, rest_hp_mult already low -> tries aggressive style
        self.db.upsert_adaptive_params(self.db.get_character_class_scope_key("global"), rest_hp_mult=1.10)
        self._seed_combats(10, damage_taken=18, ttk=8.0, xp_gained=120, result="victory")

        r1 = self.improver.review_and_refine()
        self.assertEqual(len(r1["started"]), 1)
        exp = r1["started"][0]
        self.assertEqual(exp["hypothesis"], "try_aggressive_style")
        self.assertEqual(exp["new_value"], "aggressive")
        self.assertEqual(
            self.combat.choose_recommended_combat_style(
                {"hp_cur": 150, "hp_max": 150, "room_area": "Goblin Cave"}
            ),
            "aggressive",
        )

        # Aggressive style causes a death during trial -> fail-fast revert + restore old_value + cooldown
        self._seed_combats(1, damage_taken=160, ttk=4.0, xp_gained=0, result="death")
        r2 = self.improver.review_and_refine()
        reverted = [e for e in r2["evaluated"] if e["decision"] == "reverted"]
        self.assertEqual(len(reverted), 1)
        self.assertEqual(reverted[0]["hypothesis"], "try_aggressive_style")

        ad_after = self.db.get_adaptive_params(self.db.get_character_class_scope_key("global"))
        self.assertIsNone(ad_after["preferred_style"])

        # Cooldown prevents re-proposing try_aggressive_style immediately even after new victories
        self._seed_combats(10, damage_taken=18, ttk=8.0, xp_gained=120, result="victory")
        r3 = self.improver.review_and_refine()
        started_hyps = {s["hypothesis"] for s in r3["started"]}
        self.assertNotIn("try_aggressive_style", started_hyps)

        lesson = self.db.get_process_lesson_by_key("exp:combat_survival:try_aggressive_style:character_class:kael:warrior|global")
        self.assertIsNotNone(lesson)
        self.assertEqual(int(lesson["regressions"]), 1)

    def test_3_burst_damage_shifts_gear_weights_and_changes_comparison_and_wishlist(self) -> None:
        self.db.update_character_vitals(
            char_name="Doran",
            class_name="Warrior",
            level=10,
            hp_cur=100,
            hp_max=100,
            room_area="Hobgoblin Keep",
        )
        # Seed two chest pieces: one pure offense (damroll/hitroll), one defensive (AC + HP)
        off_key = self.db.upsert_item(
            name="a spiked glass breastplate",
            keywords="spiked glass breastplate",
            item_type="armor",
            wear_location="body",
            level=8,
            stats=[("Hitroll", "4"), ("Damroll", "5")],
            raw_identify_text="Object 'spiked glass breastplate' is type armor, wear body.",
        )
        def_key = self.db.upsert_item(
            name="a heavy dwarven plate",
            keywords="heavy dwarven plate",
            item_type="armor",
            wear_location="body",
            level=8,
            stats=[("Armor Class", "12"), ("Hit points", "15")],
            raw_identify_text="Object 'heavy dwarven plate' is type armor, wear body.",
        )
        self.db.upsert_equipped_gear(
            slot="body",
            item_key=off_key,
            item_name="a spiked glass breastplate",
            keyword="breastplate",
            score=10.0,
        )
        self.db.upsert_mob("Gorstal")
        self.db.record_mob_spawn("Gorstal", "1707::Guard Captain's Quarters::Hobgoblin Keep", 1707, "Hobgoblin Keep")
        self.db.record_mob_drop("Gorstal", "a heavy dwarven plate")

        # Baseline (before burst shift): Warrior favors damroll/hitroll -> offensive breastplate wins
        cmp_before = self.equipment.compare_items(off_key, def_key)
        self.assertEqual(cmp_before["winner"].name, "a spiked glass breastplate")

        # Heavy burst damage (60 dmg out of 100 HP max = 60% >= 45%) triggers gear_weights defensive shift
        self._seed_combats(6, mob_name="Gorstal", area="Hobgoblin Keep", damage_taken=60, ttk=9.0, xp_gained=300)
        res = self.improver.review_and_refine()
        gw_exps = [s for s in res["started"] if s["domain"] == "gear_weights"]
        self.assertEqual(len(gw_exps), 1)
        self.assertEqual(gw_exps[0]["hypothesis"], "shift_gear_weights_defensive")

        ad = self.db.get_adaptive_params(self.db.get_character_class_scope_key("global"))
        self.assertGreater(float(ad["gear_weights"]["ac"]), 2.5)
        self.assertGreater(float(ad["gear_weights"]["hp"]), 1.5)

        # Now defensive plate wins compare_items() and appears on build_gear_wishlist()!
        cmp_after = self.equipment.compare_items(off_key, def_key)
        self.assertEqual(cmp_after["winner"].name, "a heavy dwarven plate")
        wishlist = self.equipment.build_gear_wishlist()
        self.assertTrue(any(w["item_name"] == "a heavy dwarven plate" for w in wishlist))


    def test_combat_and_rest_learning_are_isolated_by_character_and_remort_class(self) -> None:
        self.db.update_character_vitals(
            char_name="Kael", class_name="Warrior", level=12,
            hp_cur=140, hp_max=150, room_area="Goblin Cave",
        )
        self._seed_combats(2, damage_taken=12, xp_gained=100, resource_used=5)
        self.db.record_perf_metric("rest", 20.0, area="Goblin Cave")
        kael_logs = self.improver._query_combat_logs()
        self.assertEqual(len(kael_logs), 2)
        kael_rest = self.improver._query_rest_duration()
        self.assertEqual(kael_rest, 20.0)
        first_scope_result = self.improver.review_and_refine()
        self.assertEqual(first_scope_result["scope"], "global")
        self.assertEqual(first_scope_result["storage_scope"], self.db.get_character_class_scope_key("global"))

        # A second character of the same class must not enter Kael's windows.
        self.db.switch_active_character_snapshot("Doran")
        self.db.update_character_vitals(
            char_name="Doran", class_name="Warrior", level=30,
            hp_cur=300, hp_max=300, room_area="Goblin Cave",
        )
        self._seed_combats(5, damage_taken=100, xp_gained=900, resource_used=80)
        self.db.record_perf_metric("rest", 900.0, area="Goblin Cave")
        self.assertEqual(len(self.improver._query_combat_logs()), 5)
        self.assertEqual(self.improver._query_rest_duration(), 900.0)

        self.db.switch_active_character_snapshot("Kael")
        self.db.update_character_vitals(
            char_name="Kael", class_name="Warrior", level=12,
            hp_cur=140, hp_max=150, room_area="Goblin Cave",
        )
        self.assertEqual(len(self.improver._query_combat_logs()), 2)
        self.assertEqual(self.improver._query_rest_duration(), 20.0)

        kael_scope = self.db.get_character_class_scope_key("global")
        self.db.upsert_adaptive_params(kael_scope, rest_hp_mult=1.75)
        self.assertAlmostEqual(
            self.db.get_merged_adaptive_params(class_name="Warrior")["rest_hp_mult"], 1.75
        )
        self.db.switch_active_character_snapshot("Doran")
        self.db.update_character_vitals(char_name="Doran", class_name="Warrior", level=30)
        self.assertAlmostEqual(
            self.db.get_merged_adaptive_params(class_name="Warrior")["rest_hp_mult"], 1.4
        )

        # Remorting the same character to a different class starts a separate
        # experiment scope and cannot read the first class's combat window.
        self.db.switch_active_character_snapshot("Kael")
        self.db.update_character_vitals(char_name="Kael", class_name="Mage", level=1)
        self.assertEqual(len(self.improver._query_combat_logs()), 0)
        mage_scope_result = self.improver.review_and_refine()
        self.assertEqual(mage_scope_result["scope"], "global")
        self.assertEqual(mage_scope_result["storage_scope"], self.db.get_character_class_scope_key("global"))
        self.assertAlmostEqual(
            self.db.get_merged_adaptive_params(class_name="Mage")["rest_hp_mult"], 1.4
        )

        self.db.update_character_vitals(char_name="", class_name="")
        self.assertEqual(self.improver._query_combat_logs(), [])
        self.assertEqual(self.improver._query_rest_duration(), 0.0)
        unassigned = self.improver.review_and_refine()
        self.assertEqual(unassigned["scope"], "global")
        self.assertIsNone(unassigned["storage_scope"])
        self.assertEqual(unassigned["started"], [])


    def test_4_recheck_blocked_goals_unblocks_quest_and_flagged_item(self) -> None:
        self.db.update_character_vitals(
            char_name="Lyra",
            class_name="Thief",
            level=6,
            hp_cur=80,
            hp_max=80,
        )
        # Seed a quest marked needs_review whose target mob had no room spawn yet
        self.db.upsert_quest_record(
            "Slay Captain Gorstal",
            "Please slay Captain Gorstal inside Hobgoblin Keep.",
            status="needs_review",
            objective_type="kill",
            target_mob="Captain Gorstal",
            target_area="Hobgoblin Keep",
            quest_type="kill_mob",
            raw_assignment_text="Please slay Captain Gorstal inside Hobgoblin Keep.",
            needs_review=True,
            review_reason="missing_spawn_room",
        )
        # Flag an unidentified item while character is NOT identify_capable
        unid_key = self.db.upsert_item(
            name="an iron helmet",
            keywords="iron helmet",
            item_type="armor",
            wear_location="head",
        )
        self.db.set_kv("unidentified_items_flagged", ["an iron helmet"])
        self.assertFalse(self.equipment.is_identify_capable())

        # Now new knowledge arrives: Gorstal spawn room mapped + Nestor's Book of Identification verified
        rkey = self.db.upsert_room(
            1707,
            "Guard Captain's Quarters",
            "Hobgoblin Keep",
            exits_raw="east",
        )
        self.db.upsert_mob("Captain Gorstal")
        self.db.record_mob_spawn("Captain Gorstal", rkey, 1707, "Hobgoblin Keep")
        self.db.upsert_consumable(
            item_key="nestor:book_of_identification",
            item_name="the Book of Identification",
            keyword="identification",
            item_type="book",
            role="identify",
            use_verb="read",
            identified=True,
            needs_verification=False,
            count=1,
            source_type="shop",
            source_name="Nestor",
        )
        self.assertTrue(self.equipment.is_identify_capable())

        out = self.improver.recheck_blocked_goals()
        self.assertIn("Slay Captain Gorstal", out["unblocked_quests"])
        self.assertIn("an iron helmet", out["ready_to_identify_items"])
        self.assertTrue(out["identify_capable"])

        q_after = self.db.conn.execute(
            "SELECT status, needs_review FROM quests WHERE name = 'Slay Captain Gorstal'"
        ).fetchone()
        self.assertEqual(q_after["status"], "pending")
        self.assertEqual(int(q_after["needs_review"]), 0)

        pending_q = self.db.get_pending_identify_queue()
        self.assertTrue(any(p["item_key"] == unid_key for p in pending_q))

    def test_5_cooldown_survives_restart_and_handles_legacy_records(self) -> None:
        import time as _time
        from datetime import datetime, timezone

        wall = FakeClock(1_750_000_000.0)
        mono1 = FakeClock(50_000.0)
        imp1 = SelfImprover(db=self.db, clock=mono1, wall_clock=wall, cooldown_sec=1800.0)
        imp1._set_cooldown("combat_survival", "global", "try_aggressive_style")

        stored = self.db.get_adaptive_params("global")["extra"]["cooldowns"]
        entry = stored["combat_survival:global:try_aggressive_style"]
        self.assertIn("until_utc", entry)
        self.assertNotIn("until_clock", entry)
        self.assertAlmostEqual(float(entry["until_utc"]), 1_750_001_800.0, places=2)

        # Simulated process restart: monotonic clock resets from 50,000 -> 2.0
        mono2 = FakeClock(2.0)
        wall.advance(600.0)
        imp2 = SelfImprover(db=self.db, clock=mono2, wall_clock=wall, cooldown_sec=1800.0)
        self.assertTrue(imp2._is_on_cooldown("combat_survival", "global", "try_aggressive_style"))

        wall.advance(1205.0)
        self.assertFalse(imp2._is_on_cooldown("combat_survival", "global", "try_aggressive_style"))

        # Legacy until_clock record with valid ISO ts respects remaining duration only (never trusts until_clock)
        recent_iso = datetime.fromtimestamp(wall() - 600.0, tz=timezone.utc).isoformat()
        stale_iso = datetime.fromtimestamp(wall() - 3600.0, tz=timezone.utc).isoformat()
        self.db.upsert_adaptive_params(
            "global",
            extra={
                "cooldowns": {
                    "combat_survival:global:legacy_active": {"until_clock": 1.0, "ts": recent_iso},
                    "combat_survival:global:legacy_stale": {"until_clock": 99_999.0, "ts": stale_iso},
                    "combat_survival:global:legacy_bad": {"until_clock": 99_999.0, "ts": "invalid"},
                    "combat_survival:global:inflated": {"until_utc": wall() + 999_999.0, "ts": "invalid"},
                }
            },
        )
        self.assertTrue(imp2._is_on_cooldown("combat_survival", "global", "legacy_active"))
        self.assertFalse(imp2._is_on_cooldown("combat_survival", "global", "legacy_stale"))
        self.assertFalse(imp2._is_on_cooldown("combat_survival", "global", "legacy_bad"))
        self.assertFalse(imp2._is_on_cooldown("combat_survival", "global", "inflated"))

        # Production default clock=time.monotonic stores real UTC epoch >= 1e9
        imp_prod = SelfImprover(db=self.db, clock=_time.monotonic, cooldown_sec=1800.0)
        imp_prod._set_cooldown("combat_survival", "global", "prod_hyp")
        prod_entry = self.db.get_adaptive_params("global")["extra"]["cooldowns"]["combat_survival:global:prod_hyp"]
        self.assertGreaterEqual(float(prod_entry["until_utc"]), 1_000_000_000.0)


if __name__ == "__main__":
    unittest.main()
