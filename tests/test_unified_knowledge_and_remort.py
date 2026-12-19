"""Comprehensive integration tests for M1-M6:
- Egg.txt & Cartobot bundle knowledge import + idempotency + unified provenance hierarchy
- Phantom room sanitization, Cartobot Blackmoor guard, reconciliation, and WorldMapper.navigate_to
- Unified knowledge wiring across BotBrain subsystems & TaskPlanner decision context
- Passive SMAUG twin-panel & Chronicles help box capture with zero unknown_lines leakage
- Multi-class remort (`dualclass`) lifecycle with strict Angel/Demon exclusion & -10% skill cap
- Closed-loop learning & controlled experimentation across DB reopen
"""

from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path
from typing import Any

from dod_bot_pkg.brain import BotBrain
from dod_bot_pkg.cartobot_web import (
    reconcile_cartobot_with_local,
    sanitize_cartobot_room_flags,
)
from dod_bot_pkg.character_creation import (
    is_remort_class_eligible,
    select_remort_second_class,
)
from dod_bot_pkg.config import INELIGIBLE_REMORT_CLASSES, BotConfig
from dod_bot_pkg.db import BotDatabase
from dod_bot_pkg.self_improver import SelfImprover


class FakeMonoClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.t = float(start)

    def __call__(self) -> float:
        return self.t

    def advance(self, sec: float) -> float:
        self.t += float(sec)
        return self.t


class FakeWallClock:
    def __init__(self, start: float = 1_760_000_000.0) -> None:
        self.t = float(start)

    def __call__(self) -> float:
        return self.t

    def advance(self, sec: float) -> float:
        self.t += float(sec)
        return self.t


class UnifiedKnowledgeAndRemortTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = str(Path(self.tmp.name) / "test_unified.db")
        self.mono = FakeMonoClock()
        self.wall = FakeWallClock()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_m1_egg_and_cartobot_import_idempotency_and_unified_provenance(self) -> None:
        cfg = BotConfig(db_path=self.db_path)
        brain = BotBrain(config=cfg, clock=self.mono, wall_clock=self.wall)
        try:
            egg1 = brain.knowledge.import_egg_file(world_intel=brain.world_intel)
            self.assertGreaterEqual(int(egg1["help_captured"]), 800)
            self.assertGreaterEqual(int(egg1["hlist_entries"]), 800)
            self.assertTrue(brain.db.has_help_topic("DUALCLASS"))
            self.assertTrue(brain.db.has_help_topic("BECKLINEON CASTLE"))

            cb1 = brain.knowledge.import_cartobot_bundle()
            self.assertGreater(int(cb1["records_extracted"]), 50)
            self.assertGreater(int(cb1["claims_created"]), 0)

            # Idempotent second run
            egg2 = brain.knowledge.import_egg_file(world_intel=brain.world_intel)
            cb2 = brain.knowledge.import_cartobot_bundle()
            self.assertEqual(egg2["help_captured"], egg1["help_captured"])
            self.assertEqual(int(cb2["claims_created"]), 0)

            # Query unified guidance before live verification: documented/map_inferred -> not_yet_live_verified
            ug_doc = brain.knowledge.query_unified_guidance(
                "dualclass",
                domain="command",
                entity_type="command",
                world_intel=brain.world_intel,
            )
            self.assertIn("not_yet_live_verified", ug_doc["uncertainty_flags"])
            self.assertLessEqual(ug_doc["provenance_rank"], 3)

            # Verify live empirically validated discovery fact ranks above documented priors
            brain.db.upsert_discovery_fact(
                "fct_dualclass_verified",
                entity_type="command",
                entity_name="dualclass",
                field_name="penalty_pct",
                fact_value=10.0,
                summary="Validated -10% class2 max skill penalty",
                status="validated",
                provenance="empirical_validated",
                confidence=0.95,
                sample_count=3,
                clean_sample_count=3,
            )
            ug_live = brain.knowledge.query_unified_guidance(
                "dualclass",
                domain="command",
                entity_type="command",
                world_intel=brain.world_intel,
            )
            self.assertEqual(ug_live["provenance_tier"], "verified_mechanic")
            self.assertEqual(ug_live["provenance_rank"], 5)
            self.assertNotIn("not_yet_live_verified", ug_live["uncertainty_flags"])
        finally:
            brain.db.close()

    def test_m2_phantom_room_sanitization_cartobot_blackmoor_and_navigate_to(self) -> None:
        cfg = BotConfig(db_path=self.db_path)
        brain = BotBrain(config=cfg, clock=self.mono, wall_clock=self.wall)
        try:
            # Blackmoor must never be flagged as dangerous by Cartobot heuristics
            sanitized_flag = sanitize_cartobot_room_flags("Town of Blackmoor", "danger no_mob safe")
            self.assertNotIn("danger", sanitized_flag.lower())
            self.assertIn("safe", sanitized_flag.lower())

            # Seed clean room #1715 + #1716 AND a corrupted #1715 inventory-bleed phantom room
            rk_clean_1715 = brain.db.upsert_room(
                vnum=1715,
                title="Sentry Post",
                area="Hobgoblin Keep",
                exits_raw="north south",
                visited=True,
                is_synthetic_vnum=False,
            )
            rk_clean_1716 = brain.db.upsert_room(
                vnum=1716,
                title="Guard Barracks",
                area="Hobgoblin Keep",
                exits_raw="south",
                visited=True,
                is_synthetic_vnum=False,
            )
            rk_phantom = brain.db.upsert_room(
                vnum=1715,
                title="You are carrying:",
                area="Hobgoblin Keep",
                exits_raw="north",
                visited=True,
                is_synthetic_vnum=False,
            )
            brain.db.upsert_room_exit(rk_phantom, "north", to_room_key=rk_clean_1716)
            brain.db.upsert_room_exit(rk_clean_1715, "north", to_room_key=rk_clean_1716)
            brain.db.upsert_room_exit(rk_clean_1716, "south", to_room_key=rk_clean_1715)

            san_res = brain.mapper.sanitize_phantom_rooms()
            self.assertGreaterEqual(san_res["phantom_rooms_removed"], 1)
            self.assertIsNone(brain.db.get_room(rk_phantom))
            self.assertIsNotNone(brain.db.get_room(rk_clean_1715))

            rec = reconcile_cartobot_with_local(brain.db, world_intel=brain.world_intel)
            self.assertIsInstance(rec, dict)

            # Verify WorldMapper.navigate_to walks clean #1715 -> #1716 via CommandGate
            sent_cmds: list[str] = []

            async def _tp(cmd: str) -> list[str]:
                sent_cmds.append(cmd)
                if cmd.lower() == "north":
                    brain.db.update_character_vitals(
                        room_key=rk_clean_1716,
                        room_vnum=1716,
                        room_title="Guard Barracks",
                        room_area="Hobgoblin Keep",
                        prompt_has_vnum=1,
                    )
                    brain.mapper.current_room_key = rk_clean_1716
                    return [
                        "Guard Barracks",
                        "Rows of iron bunks line the stone walls here.",
                        "[Exits: south]",
                        "[100/100hp 100/100mana 100/100mv Room: <#1716>]>",
                    ]
                return ["Ok."]

            brain.kill_switch_active = False
            brain.gate._transport_send = _tp
            brain.db.update_character_vitals(
                char_name="Squishums",
                level=10,
                room_key=rk_clean_1715,
                room_vnum=1715,
                room_title="Sentry Post",
                room_area="Hobgoblin Keep",
                prompt_has_vnum=1,
            )
            brain.mapper.current_room_key = rk_clean_1715
            nav = asyncio.run(brain.mapper.navigate_to(rk_clean_1716, max_steps=10))
            self.assertTrue(nav["arrived"])
            self.assertEqual(nav["room_key"], rk_clean_1716)
            self.assertEqual(nav["steps"], 1)
            self.assertEqual(sent_cmds, ["north"])
        finally:
            brain.db.close()

    def test_m3_unified_wiring_and_planner_hazard_uncertainty_awareness(self) -> None:
        cfg = BotConfig(db_path=self.db_path)
        brain = BotBrain(config=cfg, clock=self.mono, wall_clock=self.wall)
        try:
            # Verify shared knowledge & world_intel across all subsystems
            for sub in (
                brain.planner,
                brain.combat,
                brain.skills,
                brain.equipment,
                brain.hunting,
                brain.quests,
                brain.survival,
                brain.mastery,
                brain.learning,
                brain.self_improver,
                brain.lesson_engine,
            ):
                self.assertIsNotNone(getattr(sub, "knowledge", None))
                self.assertIsNotNone(getattr(sub, "world_intel", None))

            # Seed empirically dangerous mob hazard + unverified current area
            brain.db.upsert_room(
                vnum=5001,
                title="Cobble Path",
                area="Quiet Road",
                exits_raw="north",
                mobs_seen=["acid slime", "a cobble goblin"],
                visited=True,
                is_synthetic_vnum=False,
            )
            brain.db.upsert_equipped_gear(
                slot="wielded",
                item_key="itm_blade",
                item_name="a sturdy steel blade",
                keyword="blade",
                score=20.0,
            )
            brain.db.upsert_equipped_gear(
                slot="body",
                item_key="itm_mail",
                item_name="chain mail armor",
                keyword="chain",
                score=15.0,
            )
            brain.db.set_inventory_snapshot(
                [
                    {"name": "a red healing potion", "keyword": "potion"},
                    {"name": "a red healing potion", "keyword": "potion"},
                    {"name": "a healing scroll", "keyword": "scroll"},
                    {"name": "a healing pill", "keyword": "pill"},
                ]
            )
            brain.db.update_character_vitals(
                char_name="Squishums",
                class_name="Warrior",
                level=15,
                hp_cur=150,
                hp_max=150,
                resource_cur=50,
                resource_max=50,
                mv_cur=100,
                mv_max=100,
                room_area="Quiet Road",
                room_title="Cobble Path",
                room_vnum=5001,
                room_key="5001::Cobble Path::Quiet Road",
            )
            brain.db.set_kv("active_hunt_target", "acid slime")
            brain.db.upsert_discovery_fact(
                "fct_hazard_slime",
                entity_type="mob",
                entity_name="acid slime",
                field_name="dangerous",
                fact_value=True,
                summary="Acid slime caused repeated deaths",
                status="validated",
                provenance="empirical_validated",
                confidence=0.95,
                sample_count=3,
                clean_sample_count=3,
            )
            brain.knowledge.record_empirical_observation(
                "acid slime killed bot repeatedly",
                subject="acid slime",
                domain="combat_encounter",
                predicate="mob_hazard",
                effects={"recommended_avoid": True, "deaths": 2, "samples": 3},
                corroborate_on_create=True,
            )

            task = brain.planner.plan_next_task(brain.db.get_character_state())
            # Must NOT hunt acid slime once empirically flagged to avoid
            self.assertNotEqual(task.target, "acid slime")
            k_ctx = (task.metadata or {}).get("knowledge_context") or {}
            self.assertTrue(bool(k_ctx))
            self.assertIn("area:not_yet_live_verified", k_ctx.get("uncertainty_flags") or [])
        finally:
            brain.db.close()

    def test_m4_passive_boxed_help_capture_no_unknown_lines_leakage(self) -> None:
        cfg = BotConfig(db_path=self.db_path)
        brain = BotBrain(config=cfg, clock=self.mono, wall_clock=self.wall)
        try:
            unknown_before = brain.db.get_unknown_lines_distinct_count(unresolved_only=True)
            lines = [
                ".----------------------------------------------------------------------------.",
                "| The Chronicles of the DoD... FENCING                                       |",
                "+----------------------------------------------------------------------------+",
                "| Syntax: automatic                                                          |",
                "| Level: 12    Class: Warrior                                                |",
                "| Fencing gives a bonus parry chance in melee combat.                        |",
                "`----------------------------------------------------------------------------'",
                "[100/100hp 100/100mana 100/100mv Room: <#100>]>",
            ]
            for ln in lines:
                brain.on_incoming_line(ln, ln)

            unknown_after = brain.db.get_unknown_lines_distinct_count(unresolved_only=True)
            self.assertEqual(unknown_after, unknown_before)
            self.assertTrue(brain.db.has_help_topic("FENCING"))
            body = brain.db.get_help_topic_body("FENCING") or ""
            self.assertIn("bonus parry chance", body.lower())
        finally:
            brain.db.close()

    def test_m5_remort_dualclass_excludes_angel_demon_applies_cap_and_isolates_chars(self) -> None:
        # Strict Angel / Demon ineligibility across all helpers
        self.assertEqual(INELIGIBLE_REMORT_CLASSES, frozenset({"angel", "demon"}))
        for bad_cls in ("Angel", "angel", "Demon", "DEMON"):
            ok, reason = is_remort_class_eligible(bad_cls, first_class="Warrior")
            self.assertFalse(ok)
            self.assertIn("ineligible_remort_class", reason)

        sel_only_bad = select_remort_second_class(
            first_class="Warrior",
            available_classes=["Angel", "Demon", "Warrior"],
        )
        self.assertIsNone(sel_only_bad["selected_class"])

        sel_good = select_remort_second_class(
            first_class="Warrior",
            available_classes=["Angel", "Demon", "Cleric", "Mage"],
        )
        self.assertIn(sel_good["selected_class"], ("Cleric", "Mage"))
        self.assertNotIn(sel_good["selected_class"].lower(), ("angel", "demon"))

        cfg = BotConfig(db_path=self.db_path, remort_auto_enabled=True)
        brain = BotBrain(config=cfg, clock=self.mono, wall_clock=self.wall)
        try:
            # Seed Class 1 Lv 100 Warrior Squishums + equipped item + skill + shared room
            rk_3001 = brain.db.upsert_room(
                vnum=3001,
                title="Temple Square",
                area="Town of Blackmoor",
                visited=True,
                is_synthetic_vnum=False,
            )
            brain.db.update_character_vitals(
                char_name="Squishums",
                class_name="Warrior",
                race="Human",
                level=100,
                hp_cur=1500,
                hp_max=1500,
                resource_cur=300,
                resource_max=300,
                mv_cur=300,
                mv_max=300,
                practice_points=0,
                room_key=rk_3001,
                room_vnum=3001,
                room_area="Town of Blackmoor",
            )
            brain.db.upsert_equipped_gear(
                slot="wielded",
                item_key="itm_gsword",
                item_name="a steel greatsword",
                keyword="greatsword",
                score=25.0,
            )
            brain.db.upsert_skill("Warrior", "skill", 90, "seventh attack", 75)
            brain.db.upsert_character_skill(
                char_name="Squishums",
                class_name="Warrior",
                skill_type="skill",
                skill_name="seventh attack",
                unlocked_level=90,
                current_pct=75,
                adept_pct=75,
                category="offensive",
            )

            # TaskPlanner at Lv 100 schedules execute_remort
            task = brain.planner.plan_next_task(brain.db.get_character_state())
            self.assertEqual(task.task_type, "mastery")
            self.assertEqual((task.metadata or {}).get("action"), "execute_remort")
            self.assertNotIn(str(task.target).lower(), ("angel", "demon"))

            # Direct attempt targeting Angel or Demon must be blocked before Gate send
            sent_cmds: list[str] = []

            async def _tp_remort(cmd: str) -> list[str]:
                sent_cmds.append(cmd)
                clow = cmd.strip().lower()
                if clow == "remove all":
                    return ["You stop using a steel greatsword."]
                if clow == "dualclass now":
                    return [
                        "Choose your second class from: Angel Demon Cleric Mage Thief",
                        "Enter class name:",
                    ]
                if clow in ("cleric", "mage", "thief", "ranger", "paladin"):
                    return ["Are you sure you wish to dualclass? (Y/N)"]
                if clow == "y":
                    return [
                        "You are reborn at level 1! Your previous skills are saved until you re-avatar.",
                    ]
                return ["Ok."]

            brain.kill_switch_active = False
            brain.gate._transport_send = _tp_remort

            bad_res = asyncio.run(
                brain.mastery.execute_remort_transition(target_second_class="Demon")
            )
            self.assertFalse(bad_res["ok"])
            self.assertIn("ineligible_remort_class", bad_res["reason"])
            self.assertEqual(sent_cmds, [])

            # Run autonomous remort via MasteryCoordinator
            m_res = asyncio.run(
                brain.mastery.execute_mastery_task(
                    "execute_remort",
                    dict(task.metadata or {}),
                    target=task.target,
                )
            )
            self.assertEqual(m_res["action"], "execute_remort")
            self.assertTrue(m_res["ok"])
            self.assertEqual(m_res["first_class"], "Warrior")
            self.assertNotIn(m_res["second_class"].lower(), ("angel", "demon", "warrior"))
            self.assertEqual(m_res["skill_max_penalty_pct"], 10)
            self.assertEqual(m_res["skills_saved"], 1)
            self.assertEqual(m_res["equipped_saved"], 1)
            self.assertIn("dualclass now", sent_cmds)

            st_after = brain.db.get_character_state()
            self.assertEqual(int(st_after["level"]), 1)
            self.assertEqual(st_after["class_name"], m_res["second_class"])

            # Verify -10% max skill cap applies to Class 2 skills (75 -> 65)
            sec_cls = m_res["second_class"]
            brain.db.upsert_skill(sec_cls, "skill", 1, "parry", 75)
            brain.db.upsert_character_skill(
                char_name="Squishums",
                class_name=sec_cls,
                skill_type="skill",
                skill_name="parry",
                unlocked_level=1,
                current_pct=65,
                adept_pct=75,
                category="defensive",
            )
            unlocked = brain.skills.get_unlocked_skills_for_character(
                class_name=sec_cls, level=1, char_name="Squishums"
            )
            parry_row = next(s for s in unlocked if s["name"] == "parry")
            self.assertEqual(parry_row["base_adept_pct"], 75)
            self.assertEqual(parry_row["skill_max_penalty_pct"], 10)
            self.assertEqual(parry_row["adept_pct"], 65)
            # At 65% current_pct, effective cap is reached so it should NOT be untrained
            untrained_names = [s["name"] for s in brain.skills.get_untrained_unlocked_skills()]
            self.assertNotIn("parry", untrained_names)

            # Verify per-character snapshot isolation preserves shared rooms & isolates remort_state
            brain.db.switch_active_character_snapshot("AltChar")
            alt_remort = brain.mastery.get_remort_state("AltChar")
            self.assertEqual(alt_remort["stage"], "class1_leveling")
            self.assertIsNone(alt_remort["second_class"])
            self.assertIsNotNone(brain.db.get_room(rk_3001))

            brain.db.switch_active_character_snapshot("Squishums")
            sq_remort = brain.mastery.get_remort_state("Squishums")
            self.assertEqual(sq_remort["stage"], "class2_leveling")
            self.assertEqual(sq_remort["second_class"], sec_cls)
            self.assertEqual(sq_remort["skill_max_penalty_pct"], 10)
        finally:
            brain.db.close()

    def test_m6_closed_loop_experiment_refutation_confounder_and_reopen_persistence(self) -> None:
        cfg = BotConfig(db_path=self.db_path)
        brain = BotBrain(config=cfg, clock=self.mono, wall_clock=self.wall)
        try:
            brain.db.update_character_vitals(
                char_name="Squishums",
                class_name="Mage",
                level=12,
                hp_cur=120,
                hp_max=120,
                resource_cur=120,
                resource_max=120,
                room_area="Academy of Myrlith",
            )
            claim = brain.db.upsert_help_claim(
                "clm_frostbolt_cost",
                topic="FROSTBOLT",
                entity_type="spell",
                entity_name="frostbolt",
                category="resource_cost",
                predicate="mana_cost",
                claim_text="frostbolt costs 10 mana",
                structured={"numeric": 10.0, "unit": "mana"},
                source_snippet="frostbolt costs 10 mana",
                provenance="documented_help",
            )
            hyp = brain.world_intel.create_hypothesis_from_claim(
                claim,
                test_commands=["cast 'frostbolt' dummy"],
                control_commands=["score"],
                min_clean_trials=3,
                min_control_trials=1,
            )
            hid = hyp["hypothesis_id"]

            # Control trial
            brain.world_intel.record_controlled_trial(
                hid,
                char_key="squishums",
                trial_arm="control",
                command="score",
                pre_state={"hp_cur": 120, "hp_max": 120, "resource_cur": 120},
                raw_response="ok",
                plain_response="You are level 12.",
                post_state={"hp_cur": 120, "hp_max": 120, "resource_cur": 120},
                observed_metric=0.0,
            )
            # Confounded trial (regeneration tick) must NOT count toward clean treatment trials
            brain.world_intel.record_controlled_trial(
                hid,
                char_key="squishums",
                trial_arm="treatment",
                command="cast 'frostbolt' dummy",
                pre_state={"hp_cur": 120, "hp_max": 120, "resource_cur": 120},
                raw_response="regen",
                plain_response="You feel the tick of regeneration restoring you.",
                post_state={"hp_cur": 120, "hp_max": 120, "resource_cur": 115},
                observed_metric=5.0,
            )
            self.assertEqual(int(brain.db.get_mechanic_hypothesis(hid)["confounded_trial_count"]), 1)
            self.assertEqual(int(brain.db.get_mechanic_hypothesis(hid)["treatment_count"]), 0)

            # 3 clean trials consistently costing 25 mana refute documented 10 mana claim
            for _ in range(3):
                brain.world_intel.record_controlled_trial(
                    hid,
                    char_key="squishums",
                    trial_arm="treatment",
                    command="cast 'frostbolt' goblin",
                    pre_state={"hp_cur": 120, "hp_max": 120, "resource_cur": 120},
                    raw_response="hit",
                    plain_response="A jagged lance of frost strikes the goblin.",
                    post_state={"hp_cur": 120, "hp_max": 120, "resource_cur": 95},
                    observed_metric=25.0,
                )

            ref_hyp = brain.db.get_mechanic_hypothesis(hid)
            self.assertEqual(ref_hyp["status"], "refuted")
            self.assertEqual(len(brain.db.list_discovery_contradictions(entity_type="spell", entity_name="frostbolt")), 1)
            self.assertEqual(len(brain.db.get_knowledge_contradictions(entity_type="spell", entity_name="frostbolt")), 1)

            # SelfImprover positive experiment -> persisted into KnowledgeManager across reopen
            for _ in range(10):
                brain.db.insert_combat_log(
                    mob_name="a goblin",
                    room_key="r1",
                    room_vnum=1,
                    area="Academy of Myrlith",
                    actions=["kill"],
                    damage_dealt_events=2,
                    damage_taken=8,
                    resource_type="mana",
                    resource_used=10,
                    resource_gained=0,
                    time_to_kill_sec=6.0,
                    rounds=2,
                    xp_gained=100,
                    result="victory",
                )
            for _ in range(4):
                brain.db.record_perf_metric("rest", 25.0, area="Academy of Myrlith")

            si: SelfImprover = brain.self_improver
            r_start = si.review_and_refine()
            self.assertEqual(len(r_start["started"]), 1)
            for _ in range(si.default_target_samples):
                brain.db.insert_combat_log(
                    mob_name="a goblin",
                    room_key="r1",
                    room_vnum=1,
                    area="Academy of Myrlith",
                    actions=["kill"],
                    damage_dealt_events=1,
                    damage_taken=6,
                    resource_type="mana",
                    resource_used=10,
                    resource_gained=0,
                    time_to_kill_sec=2.0,
                    rounds=1,
                    xp_gained=150,
                    result="victory",
                )
            r_eval = si.review_and_refine()
            self.assertEqual(r_eval["evaluated"][0]["decision"], "kept")
        finally:
            brain.db.close()

        # Reopen fresh BotBrain against the same SQLite DB and verify persistence
        brain2 = BotBrain(config=BotConfig(db_path=self.db_path), clock=self.mono, wall_clock=self.wall)
        try:
            self.assertEqual(len(brain2.db.list_discovery_contradictions(entity_type="spell", entity_name="frostbolt")), 1)
            self.assertEqual(len(brain2.db.get_knowledge_contradictions(entity_type="spell", entity_name="frostbolt")), 1)
            ug_fb = brain2.knowledge.query_unified_guidance(
                "frostbolt",
                entity_type="spell",
                world_intel=brain2.world_intel,
            )
            self.assertTrue(ug_fb["contradictions_detected"])
            self.assertIn("open_contradictions_present", ug_fb["uncertainty_flags"])
            exps = brain2.db.get_strategy_experiments(status="kept")
            self.assertGreaterEqual(len(exps), 1)
        finally:
            brain2.db.close()


if __name__ == "__main__":
    unittest.main()
