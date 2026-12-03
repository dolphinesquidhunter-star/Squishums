"""Tests verifying <100 leveling focus and 100+ quest-first endgame priority."""

from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from typing import Any

from dod_bot_pkg.area_readiness import AreaReadinessManager
from dod_bot_pkg.bosses import BossEngine
from dod_bot_pkg.catalogue import CatalogueManager
from dod_bot_pkg.combat import CombatEngine
from dod_bot_pkg.command_gate import CommandGate
from dod_bot_pkg.config import BotConfig
from dod_bot_pkg.db import BotDatabase
from dod_bot_pkg.equipment import EquipmentManager
from dod_bot_pkg.hunting import HuntingManager
from dod_bot_pkg.ladder import AreaLadderManager
from dod_bot_pkg.learning import LearningEngine
from dod_bot_pkg.mapper import WorldMapper
from dod_bot_pkg.mastery import MasteryCoordinator
from dod_bot_pkg.orchestrator import BotOrchestrator
from dod_bot_pkg.planner import TaskPlanner
from dod_bot_pkg.quest_catalog import QuestCatalogManager
from dod_bot_pkg.quests import QuestManager
from dod_bot_pkg.run_analyzer import RunAnalyzer
from dod_bot_pkg.skills import SkillsManager
from dod_bot_pkg.survival import SurvivalPlanner


class FakeClock:
    def __init__(self, now: float = 10000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, sec: float) -> None:
        self.now += sec


class TestProgressionLevelingAndEndgameQuesting(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "prog_test.db"
        self.mastery_report = Path(self.tmp.name) / "mastery_report.txt"
        self.quest_report = Path(self.tmp.name) / "quest_report.txt"
        self.progress_report = Path(self.tmp.name) / "progress_report.txt"
        self.knowledge_report = Path(self.tmp.name) / "knowledge_report.txt"
        self.db = BotDatabase(self.db_path)
        self.clock = FakeClock()

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def _build_stack(self, transport: Any) -> dict[str, Any]:
        cfg = BotConfig(mastery_report_path=str(self.mastery_report), max_mortal_level=100)
        gate = CommandGate(self.db, transport, clock=self.clock)
        surv = SurvivalPlanner(self.db, gate, clock=self.clock)
        combat = CombatEngine(self.db, gate, surv, clock=self.clock)
        skills = SkillsManager(self.db, gate, surv)
        equip = EquipmentManager(self.db, gate, surv, clock=self.clock)
        cat = CatalogueManager(self.db, gate, surv, clock=self.clock)
        mapper = WorldMapper(self.db, gate, mirror_to_mudlet=False)
        bosses = BossEngine(self.db, gate, surv, clock=self.clock)
        area_readiness = AreaReadinessManager(self.db, bosses=bosses, survival=surv)
        ladder = AreaLadderManager(self.db, gate, clock=self.clock)
        hunting = HuntingManager(
            self.db,
            gate,
            bosses=bosses,
            combat=combat,
            skills=skills,
            area_readiness=area_readiness,
            ladder=ladder,
        )
        ra = RunAnalyzer(self.db)
        learning = LearningEngine(
            self.db,
            report_path=self.progress_report,
            knowledge_report_path=self.knowledge_report,
            equipment=equip,
            bosses=bosses,
            clock=self.clock,
        )
        cat_mgr = QuestCatalogManager(self.db, report_path=self.quest_report)
        qm = QuestManager(
            self.db,
            gate,
            surv,
            learning=learning,
            catalogue=cat_mgr,
            combat=combat,
            skills=skills,
            bosses=bosses,
            quest_report_path=str(self.quest_report),
        )
        mastery = MasteryCoordinator(
            self.db,
            config=cfg,
            report_path=self.mastery_report,
            max_mortal_level=100,
            area_readiness=area_readiness,
            catalogue=cat,
            equipment=equip,
            quests=qm,
            hunting=hunting,
            bosses=bosses,
            skills=skills,
            combat=combat,
            survival=surv,
            mapper=mapper,
            gate=gate,
            clock=self.clock,
        )
        learning.mastery = mastery
        planner = TaskPlanner(
            self.db,
            surv,
            combat,
            skills,
            equip,
            quests=qm,
            learning=learning,
            mapper=mapper,
            bosses=bosses,
            catalogue=cat,
            hunting=hunting,
            area_readiness=area_readiness,
            ladder=ladder,
            mastery=mastery,
        )
        orch = BotOrchestrator(
            db=self.db,
            gate=gate,
            survival=surv,
            combat=combat,
            skills=skills,
            equipment=equip,
            mapper=mapper,
            catalogue=cat,
            planner=planner,
            quests=qm,
            learning=learning,
            bosses=bosses,
            hunting=hunting,
            run_analyzer=ra,
            area_readiness=area_readiness,
            ladder=ladder,
            mastery=mastery,
            clock=self.clock,
        )
        return {
            "cfg": cfg,
            "gate": gate,
            "survival": surv,
            "combat": combat,
            "skills": skills,
            "equipment": equip,
            "catalogue": cat,
            "mapper": mapper,
            "bosses": bosses,
            "area_readiness": area_readiness,
            "ladder": ladder,
            "hunting": hunting,
            "learning": learning,
            "quest_catalog": cat_mgr,
            "quests": qm,
            "mastery": mastery,
            "planner": planner,
            "orchestrator": orch,
        }

    def _equip_basic_set(self) -> None:
        self.db.upsert_equipped_gear(
            slot="wield",
            item_key="steel sword::weapon::10::2",
            item_name="a steel sword",
            keyword="sword",
            score=35.0,
        )
        self.db.upsert_equipped_gear(
            slot="body",
            item_key="leather jerkin::armor::5::2",
            item_name="a leather jerkin",
            keyword="jerkin",
            score=20.0,
        )
        self.db.upsert_equipped_gear(
            slot="head",
            item_key="iron helm::armor::4::2",
            item_name="an iron helm",
            keyword="helm",
            score=15.0,
        )
        self.db.upsert_consumable(
            item_key="healing potion::potion::1::1",
            item_name="a healing potion",
            keyword="potion",
            item_type="potion",
            role="healing",
            effects=["cure serious"],
            count=4,
            identified=True,
        )

    def test_level_15_prioritizes_leveling_progression_over_non_bottleneck_quests_and_sweeps(self) -> None:
        self.db.upsert_area("Hobgoblin Keep", level_range="1-12", raw_line="{1 12} Hobgoblin Keep", rec_min_level=1, rec_max_level=12)
        self.db.upsert_area("Tropical Forest", level_range="8-16", raw_line="{8 16} Tropical Forest", rec_min_level=8, rec_max_level=16)
        self.db.upsert_area("Towers Pendant", level_range="12-22", raw_line="{12 22} Towers Pendant", rec_min_level=12, rec_max_level=22)

        r_keep = self.db.upsert_room(1607, "West Wing", "Hobgoblin Keep", visited=True)
        r_trail = self.db.upsert_room(500, "Jungle Trail", "Tropical Forest", visited=True)
        r_grove = self.db.upsert_room(501, "Sunlit Grove", "Tropical Forest", visited=True)
        r_tower_entry = self.db.upsert_room(700, "Pendant Steps", "Towers Pendant", visited=True)

        self.db.upsert_room_exit(r_trail, "east", to_room_key=r_grove, to_vnum=501, verified=True)
        self.db.upsert_room_exit(r_grove, "west", to_room_key=r_trail, to_vnum=500, verified=True)
        self.db.upsert_room_exit(r_trail, "west", to_room_key=r_keep, to_vnum=1607, verified=True)
        self.db.upsert_room_exit(r_keep, "east", to_room_key=r_trail, to_vnum=500, verified=True)
        self.db.upsert_room_exit(r_grove, "north", to_room_key=r_tower_entry, to_vnum=700, verified=True)
        self.db.upsert_room_exit(r_tower_entry, "south", to_room_key=r_grove, to_vnum=501, verified=True)

        self.db.update_character_vitals(
            char_name="Kaelen",
            class_name="Warrior",
            level=15,
            hp_cur=280,
            hp_max=280,
            resource_type="m",
            resource_cur=150,
            resource_max=150,
            mv_cur=220,
            mv_max=220,
            inventory_count=2,
            carrying_max=25,
            weight_cur=20,
            weight_max=250,
            practice_points=0,
            train_points=0,
            room_vnum=500,
            room_title="Jungle Trail",
            room_area="Tropical Forest",
            room_key=r_trail,
        )
        self._equip_basic_set()

        # Non-bottleneck quests (both general and clerk) + uncatalogued shop must NOT hijack Lv 15 leveling!
        self.db.upsert_quest_record(
            name="Side Errand",
            raw_line="Side Errand (pending)",
            source_type="general",
            status="pending",
            objective_type="kill",
            target_mob="a swamp toad",
            target_area="Tropical Forest",
            rewards_text="silver",
        )
        self.db.upsert_quest_record(
            name="Clerk Bounty",
            raw_line="Clerk Bounty (pending)",
            source_type="clerk",
            giver_room_key=r_trail,
            status="pending",
            objective_type="kill",
            target_mob="a swamp toad",
            target_area="Tropical Forest",
            rewards_text="gold",
        )
        self.db.upsert_shop("Jungle Trader", r_trail, 500, "Tropical Forest", raw_list_text="")

        # Mobs in r_trail: lower-XP unverified beetle vs higher-XP consider-verified wild boar vs unsafe dragon
        self.db.upsert_mob("a tiny beetle")
        self.db.upsert_mob(
            "a wild boar",
            consider_text="You could kill a wild boar easily.",
            mob_level=14,
            equipment_inspected=True,
        )
        self.db.upsert_mob(
            "an elder dragon",
            consider_text="You would be slaughtered!",
            mob_level=95,
            equipment_inspected=True,
        )
        self.db.record_mob_spawn("a tiny beetle", r_trail, 500, "Tropical Forest")
        self.db.record_mob_spawn("a wild boar", r_trail, 500, "Tropical Forest")
        self.db.record_mob_spawn("an elder dragon", r_trail, 500, "Tropical Forest")
        self.db.record_kill("a wild boar", r_trail, 500, "Tropical Forest", xp_gained=240, time_to_kill_sec=6.0)
        self.db.record_kill("a tiny beetle", r_trail, 500, "Tropical Forest", xp_gained=40, time_to_kill_sec=6.0)
        self.db.conn.execute(
            "UPDATE rooms SET mobs_seen_json = ? WHERE room_key = ?",
            (json.dumps(["a tiny beetle", "a wild boar", "an elder dragon"]), r_trail),
        )
        self.db.conn.commit()

        stack = self._build_stack(lambda _c: asyncio.sleep(0, result=[]))
        planner: TaskPlanner = stack["planner"]
        st = self.db.get_character_state()

        # 1. Hunts highest-XP/min consider-verified safe mob in current room (ahead of non-bottleneck quests & shop sweeps)
        p1 = planner.plan_next_task(st)
        self.assertEqual(p1.task_type, "hunting")
        self.assertEqual(p1.metadata.get("action"), "pick_and_hunt")
        self.assertEqual(p1.metadata.get("mob_name"), "a wild boar")

        # 2. Clear mobs in current room; seed a Keep (1-12) mob AND a Tropical Forest (8-16) mob in r_grove
        #    Lv 15 must NOT regress back to Keep (1-12) and must route to Tropical Forest mob room!
        self.db.conn.execute("UPDATE rooms SET mobs_seen_json = '[]' WHERE room_key = ?", (r_trail,))
        self.db.upsert_mob("a weak goblin", consider_text="Easy kill.", mob_level=4, equipment_inspected=True)
        self.db.record_mob_spawn("a weak goblin", r_keep, 1607, "Hobgoblin Keep")
        self.db.upsert_mob("a jungle panther", consider_text="You could kill a jungle panther.", mob_level=14, equipment_inspected=True)
        self.db.record_mob_spawn("a jungle panther", r_grove, 501, "Tropical Forest")
        self.db.conn.execute("UPDATE rooms SET mobs_seen_json = ? WHERE room_key = ?", (json.dumps(["a jungle panther"]), r_grove))
        self.db.conn.execute("UPDATE rooms SET mobs_seen_json = ? WHERE room_key = ?", (json.dumps(["a weak goblin"]), r_keep))
        self.db.conn.commit()

        p2 = planner.plan_next_task(self.db.get_character_state())
        self.assertEqual(p2.task_type, "travel")
        self.assertEqual(p2.metadata.get("action"), "move_to_mob_room")
        self.assertEqual(p2.target, r_grove)

        # 3. Area graduation when Lv 18 exceeds Tropical Forest (8-16), skipping unsafe candidate areas
        self.db.upsert_area("Volcano Core", level_range="15-25", raw_line="{15 25} Volcano Core", avg_mob_level=60, rec_min_level=15, rec_max_level=25)
        self.db.upsert_area_ladder("Volcano Core", min_level=15, max_level=25, est_xp_per_hour=99999.0, route_hint="north", verified=True)
        r_volc = self.db.upsert_room(9999, "Lava Rim", "Volcano Core", visited=True)
        self.db.upsert_mob("a lava titan", consider_text="You would be slaughtered!", mob_level=60)
        self.db.record_mob_spawn("a lava titan", r_volc, 9999, "Volcano Core")
        self.db.update_character_vitals(level=18)
        # Verify AreaReadiness marks Volcano Core unsafe, while Towers Pendant (12-22) is safe
        self.assertFalse(stack["area_readiness"].evaluate_area_for_mapping("Volcano Core").safe)
        p3 = planner.plan_next_task(self.db.get_character_state())
        self.assertEqual(p3.task_type, "travel")
        self.assertEqual(p3.metadata.get("action"), "relocate_zone")
        self.assertEqual(p3.target, "Towers Pendant")

        # 4. Explore verified reachable safe unexplored exits when no safe hunt target/upgrade is available
        self.db.conn.execute("DELETE FROM kill_history")
        self.db.upsert_area_ladder("Towers Pendant", min_level=12, max_level=22, est_xp_per_hour=8000.0, verified=True)
        self.db.update_character_vitals(level=15, room_vnum=700, room_title="Pendant Steps", room_area="Towers Pendant", room_key=r_tower_entry)
        self.db.conn.execute("DELETE FROM mob_spawns")
        self.db.conn.execute("UPDATE rooms SET mobs_seen_json = '[]'")
        self.db.upsert_room_exit(r_tower_entry, "east", to_room_key=None, verified=False)
        self.db.conn.commit()
        p4 = planner.plan_next_task(self.db.get_character_state())
        self.assertEqual(p4.task_type, "travel")
        self.assertEqual(p4.metadata.get("action"), "explore")

        # 5. QUEST_PRIORITY_MIN_LEVEL (80) & bottleneck bypass still prioritize quests cleanly
        self.db.update_character_vitals(level=82)
        p5 = planner.plan_next_task(self.db.get_character_state())
        self.assertEqual(p5.task_type, "quest")

        self.db.update_character_vitals(level=15)
        self.db.upsert_level_xp_curve(level=13, xp_needed=1000, observed_xp_per_hour=5000.0)
        self.db.upsert_level_xp_curve(level=14, xp_needed=1100, observed_xp_per_hour=5200.0)
        self.db.upsert_level_xp_curve(level=15, xp_needed=6000, observed_xp_per_hour=900.0)
        p_bn = planner.plan_next_task(self.db.get_character_state())
        self.assertEqual(p_bn.task_type, "quest")
        self.assertTrue(p_bn.metadata.get("bottleneck_bypass"))

    def test_level_100_prioritizes_questing_first_then_falls_back_to_mastery_sweeps(self) -> None:
        self.db.upsert_area("Sunvale", "{ 1 100} Sunvale", level_range="1-100", rec_min_level=1, rec_max_level=100)
        self.db.upsert_area("Crystal Caverns", "{ 1 90} Crystal Caverns", level_range="1-90", rec_min_level=1, rec_max_level=90)

        r_town = self.db.upsert_room(1000, "Sunvale Plaza", "Sunvale", visited=True)
        r_qm = self.db.upsert_room(1002, "Quest Hall", "Sunvale", visited=True)
        r_field = self.db.upsert_room(1001, "Sunvale Meadow", "Sunvale", visited=True)
        self.db.upsert_room_exit(r_town, "north", to_room_key=r_qm, to_vnum=1002, verified=True)
        self.db.upsert_room_exit(r_qm, "south", to_room_key=r_town, to_vnum=1000, verified=True)
        self.db.upsert_room_exit(r_town, "east", to_room_key=r_field, to_vnum=1001, verified=True)
        self.db.upsert_room_exit(r_field, "west", to_room_key=r_town, to_vnum=1000, verified=True)
        # Safe unexplored frontier east from r_field
        self.db.upsert_room_exit(r_field, "east", to_room_key=None, verified=False)

        self.db.upsert_mob("a dusty beetle")
        self.db.record_mob_spawn("a dusty beetle", r_town, 1000, "Sunvale")
        self.db.upsert_mob("a moss slime", consider_text="Easy kill.", mob_level=10, equipment_inspected=True)
        self.db.record_mob_spawn("a moss slime", r_field, 1001, "Sunvale")
        self.db.upsert_mob("the Guild Questmaster", consider_text="An even match.", mob_level=100, equipment_inspected=True)
        self.db.record_mob_spawn("the Guild Questmaster", r_qm, 1002, "Sunvale")
        self.db.conn.execute(
            "UPDATE rooms SET mobs_seen_json = ? WHERE room_key = ?",
            (json.dumps(["a dusty beetle"]), r_town),
        )
        self.db.conn.execute(
            "UPDATE rooms SET mobs_seen_json = ? WHERE room_key = ?",
            (json.dumps(["a moss slime"]), r_field),
        )
        self.db.conn.execute(
            "UPDATE rooms SET mobs_seen_json = ? WHERE room_key = ?",
            (json.dumps(["the Guild Questmaster"]), r_qm),
        )

        # Uncatalogued shop + pending identify queue + flagged unidentified item
        self.db.upsert_shop("Old Alchemist", r_town, 1000, "Sunvale", raw_list_text="")
        self.db.enqueue_identify_item("a glowing ring::jewelry::::", "a glowing ring", "ring", source="loot")
        self.db.set_kv("unidentified_items_flagged", ["a glowing ring"])
        self.db.upsert_skill("Mage", "spell", 10, "identify", 95)
        self.db.upsert_character_skill(
            char_name="Alden",
            class_name="Mage",
            skill_type="spell",
            skill_name="identify",
            unlocked_level=10,
            current_pct=95,
            adept_pct=95,
            category="utility",
        )
        self._equip_basic_set()

        # Active in_progress quest + solvable catalog quest
        self.db.upsert_quest_record(
            name="Active Slime Hunt",
            raw_line="Active Slime Hunt (in_progress)",
            source_type="general",
            status="in_progress",
            objective_type="kill",
            target_mob="a moss slime",
            target_area="Sunvale",
            rewards_text="glory",
        )
        self.db.update_character_vitals(
            char_name="Alden",
            class_name="Mage",
            level=100,
            hp_cur=900,
            hp_max=900,
            resource_type="m",
            resource_cur=800,
            resource_max=800,
            mv_cur=300,
            mv_max=300,
            inventory_count=2,
            carrying_max=30,
            weight_cur=20,
            weight_max=300,
            practice_points=0,
            train_points=0,
            room_vnum=1000,
            room_title="Sunvale Plaza",
            room_area="Sunvale",
            room_key=r_town,
        )

        sent: list[str] = []
        current_rk = r_town

        async def transport(cmd: str) -> list[str]:
            nonlocal current_rk
            sent.append(cmd)
            if cmd == "north":
                current_rk = r_qm
                self.db.update_character_vitals(room_vnum=1002, room_title="Quest Hall", room_area="Sunvale", room_key=r_qm)
                stack["mapper"].current_room_key = r_qm
                return ["Quest Hall", "the Guild Questmaster is here.", "[Exits: south]"]
            if cmd == "south":
                current_rk = r_town
                self.db.update_character_vitals(room_vnum=1000, room_title="Sunvale Plaza", room_area="Sunvale", room_key=r_town)
                stack["mapper"].current_room_key = r_town
                return ["Sunvale Plaza", "a dusty beetle", "[Exits: north east]"]
            if cmd == "east":
                if current_rk == r_town:
                    current_rk = r_field
                    self.db.update_character_vitals(room_vnum=1001, room_title="Sunvale Meadow", room_area="Sunvale", room_key=r_field)
                    stack["mapper"].current_room_key = r_field
                    return ["Sunvale Meadow", "a moss slime", "[Exits: east west]"]
                r_cavern = self.db.upsert_room(2000, "Crystal Gate", "Crystal Caverns", visited=True)
                self.db.upsert_room_exit(r_field, "east", to_room_key=r_cavern, to_vnum=2000, verified=True)
                self.db.upsert_room_exit(r_cavern, "west", to_room_key=r_field, to_vnum=1001, verified=True)
                current_rk = r_cavern
                self.db.update_character_vitals(room_vnum=2000, room_title="Crystal Gate", room_area="Crystal Caverns", room_key=r_cavern)
                stack["mapper"].current_room_key = r_cavern
                return ["Crystal Gate", "[Exits: west]"]
            if cmd == "west":
                current_rk = r_field if current_rk != r_field else r_town
                return ["Ok."]
            if cmd == "quest request":
                return [
                    "The Guild Questmaster tells you 'Your quest is to slay a moss slime in Sunvale!'",
                    "You have 15 minutes to complete this quest.",
                ]
            if cmd in ("kill slime", "kill moss"):
                self.db.update_character_vitals(in_combat=False)
                self.db.record_kill("a moss slime", r_field, 1001, "Sunvale", 120, time_to_kill_sec=2.0)
                return ["a moss slime is DEAD!!", "You receive 120 experience points."]
            if cmd.startswith("cast 'identify'"):
                return ["Object 'a glowing ring' is type armor.", "Weight 1, value 100, level 10."]
            if cmd == "list":
                return ["[Lv Price Qty] Item", "[10   100 ---] a healing potion"]
            if cmd == "consider beetle":
                return ["A dusty beetle is level 12 and looks easy."]
            if cmd == "look beetle":
                return ["A dusty beetle.", "a dusty beetle is using:", "<worn on body>      a chitin shell"]
            return ["Ok."]

        stack = self._build_stack(transport)
        planner: TaskPlanner = stack["planner"]
        mastery: MasteryCoordinator = stack["mastery"]
        qm: QuestManager = stack["quests"]
        stack["mapper"].current_room_key = r_town

        # 0. Survival STILL beats everything at Lv 100
        stack["survival"].start_corpse_timer(room_vnum=999, room_key="999::Crypt::Crypt")
        self.assertEqual(planner.plan_next_task(self.db.get_character_state()).task_type, "corpse_recovery")
        self.db.set_kv("corpse_recovery", None)

        # 1. Active in_progress quest wins FIRST over identify_queue, uninspected mob, uncatalogued shop, and frontier
        p1 = planner.plan_next_task(self.db.get_character_state())
        self.assertEqual(p1.task_type, "quest")
        self.assertEqual(p1.target, "Active Slime Hunt")
        self.assertEqual(mastery.choose_next_completionist_task(self.db.get_character_state())["action"], "mastery_quest")

        # Complete active quest -> add solvable catalog quest
        self.db.update_quest_status("Active Slime Hunt", status="completed")
        stack["quest_catalog"].ingest_help_entry(
            "SLIME PURGE",
            (
                "Slime Purge\nSlay a moss slime within Sunvale.\n\n"
                "Suggested Level : 20\nDifficulty : Easy\nQuest Points : Good\n"
                "Mobiles : Easy\nPuzzle : None\nEquipment : Poor\n"
            ),
        )
        p2 = planner.plan_next_task(self.db.get_character_state())
        self.assertEqual(p2.task_type, "quest")
        self.assertEqual(p2.metadata.get("action"), "mastery_quest")
        self.assertEqual(p2.target, "Slime Purge")

        # Complete catalog quest -> check unverified 'quest request' NEVER selects questmaster or emits 'quest request'
        self.db.update_quest_status("Slime Purge", status="completed")
        p_unverified = planner.plan_next_task(self.db.get_character_state())
        self.assertNotIn(p_unverified.metadata.get("action"), ("route_quest_hub", "request_questmaster"))
        self.assertFalse(any("quest request" in c for c in sent))

        # Verify 'quest request' in help quests -> Lv 100 routes to questmaster FIRST before non-quest sweeps!
        self.db.upsert_help_topic(
            "QUESTS",
            0,
            ["QUESTS"],
            "QUESTS",
            body_plain="Commands: quest request, quest info, quest complete, quest abandon.\n",
        )
        p3 = planner.plan_next_task(self.db.get_character_state())
        self.assertEqual(p3.task_type, "quest")
        self.assertEqual(p3.metadata.get("action"), "route_quest_hub")
        self.assertEqual(p3.metadata.get("mode"), "questmaster")

        # Execute orchestrator step -> moves north & requests quest from questmaster (verified command!)
        stack["orchestrator"].start("#botstart")
        asyncio.run(stack["orchestrator"].step_once())
        self.assertIn("quest request", sent)

        # Put questmaster/quests on completion -> Lv 100 now cleanly falls back to non-quest mastery sweeps
        for q in self.db.get_quests():
            self.db.update_quest_status(q["name"], status="completed")
        stack["gate"]._apply_failure_cooldown(f"quest:questmaster_request:{r_qm}", self.clock())
        self.db.set_kv("unidentified_items_flagged", [])

        m_task = mastery.choose_next_completionist_task(self.db.get_character_state())
        self.assertIsNotNone(m_task)
        self.assertEqual(m_task["action"], "mastery_drain_identify")
        p4 = planner.plan_next_task(self.db.get_character_state())
        self.assertEqual(p4.metadata.get("action"), "mastery_drain_identify")


if __name__ == "__main__":
    unittest.main()
