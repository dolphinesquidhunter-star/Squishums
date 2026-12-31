"""Endgame Completionist Coordinator & Mastery Dashboard tests."""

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


class TestCompletionistMastery(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "mastery.db"
        self.report_path = Path(self.tmp.name) / "docs" / "mastery_report.txt"
        self.progress_path = Path(self.tmp.name) / "docs" / "progress_report.txt"
        self.knowledge_path = Path(self.tmp.name) / "docs" / "knowledge_report.txt"
        self.quest_report_path = Path(self.tmp.name) / "docs" / "quest_report.txt"
        self.db = BotDatabase(self.db_path)
        self.clock = FakeClock()

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def test_endgame_completionist_sweep_all_axes_and_report_accuracy(self) -> None:
        # 1. Seed character at max mortal level (100) + Glory + help glory + verified helps/commands
        self.db.upsert_help_topic(
            "GLORY",
            1,
            ["GLORY"],
            "GLORY",
            body_plain="Glory points are awarded for quest victories and can be spent at the Glory Shop.",
        )
        self.db.upsert_help_topic(
            "QUESTS",
            0,
            ["QUESTS"],
            "QUESTS",
            body_plain="Syntax: quests\nCommands: quest request, quest complete, look, consider, list, cast.",
        )
        self.db.upsert_help_topic("PENDING_HELP", 0, ["PENDING_HELP"], "PENDING_HELP", body_plain="")
        self.db.upsert_command_registry(command_name="look", help_verified=True, help_keyword="LOOK")
        self.db.upsert_command_registry(command_name="consider", help_verified=True, help_keyword="CONSIDER")
        self.db.upsert_command_registry(command_name="list", help_verified=False)

        self.db.upsert_area("Sunvale", "{ 1 100} Elder Sunvale", level_range="1-100", rec_min_level=1, rec_max_level=100)
        self.db.upsert_area("Crystal Caverns", "{ 1 90} Crystal Caverns", level_range="1-90", rec_min_level=1, rec_max_level=90)

        r_town = self.db.upsert_room(1000, "Sunvale Plaza", "Sunvale", visited=True)
        r_field = self.db.upsert_room(1001, "Sunvale Meadow", "Sunvale", visited=True)
        r_cavern = self.db.upsert_room(2000, "Crystal Gate", "Crystal Caverns", visited=False)
        self.db.upsert_room_exit(r_town, "east", to_room_key=r_field, to_vnum=1001, verified=True)
        self.db.upsert_room_exit(r_field, "west", to_room_key=r_town, to_vnum=1000, verified=True)
        # Unexplored safe frontier east from r_field into Crystal Caverns
        self.db.upsert_room_exit(r_field, "east", to_room_key=None, verified=False)

        # Mobs in rooms:
        # - dusty beetle: uninspected (missing consider_text and equipment_inspected=0) -> 0 kills
        # - moss slime: inspected already, needs 3 kills for drop confidence
        # - Midgaard cityguard & Old Alchemist: MUST be excluded from safe drop farming!
        self.db.upsert_mob("a dusty beetle")
        self.db.record_mob_spawn("a dusty beetle", r_town, 1000, "Sunvale")
        self.db.upsert_mob("a moss slime", consider_text="You could kill a moss slime easily.", mob_level=10, equipment_inspected=True)
        self.db.record_mob_spawn("a moss slime", r_field, 1001, "Sunvale")
        self.db.upsert_mob("Midgaard cityguard", consider_text="An even match.", mob_level=50, equipment_inspected=True)
        self.db.record_mob_spawn("Midgaard cityguard", r_town, 1000, "Sunvale")
        self.db.upsert_mob("Old Alchemist", consider_text="An even match.", mob_level=50, equipment_inspected=True)
        self.db.record_mob_spawn("Old Alchemist", r_town, 1000, "Sunvale")

        # Update rooms mobs_seen_json
        self.db.conn.execute(
            "UPDATE rooms SET mobs_seen_json = ? WHERE room_key = ?",
            (json.dumps(["a dusty beetle", "Old Alchemist", "Midgaard cityguard"]), r_town),
        )
        self.db.conn.execute(
            "UPDATE rooms SET mobs_seen_json = ? WHERE room_key = ?",
            (json.dumps(["a moss slime"]), r_field),
        )
        self.db.conn.commit()

        # Uncatalogued shop in r_town
        self.db.upsert_shop("Old Alchemist", r_town, 1000, "Sunvale", raw_list_text="")

        # Pending identify_queue item
        self.db.upsert_item("a glowing amulet", "glowing amulet", source="loot")
        self.db.enqueue_identify_item(
            "a glowing amulet::jewelry::::", "a glowing amulet", "amulet", source="loot"
        )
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
        self.db.upsert_consumable(
            item_key="healing potion::potion::1::1",
            item_name="healing potion",
            keyword="potion",
            item_type="potion",
            role="healing",
            effects=["cure critical"],
            count=5,
            identified=True,
        )
        self.db.upsert_equipped_gear(
            slot="wield",
            item_key="runic staff::weapon::20::4",
            item_name="a runic staff",
            keyword="staff",
            score=40.0,
        )

        # Quests: 1 solvable catalog quest + 1 unsolvable puzzle_solvable=0 catalog quest
        cat_mgr = QuestCatalogManager(self.db, report_path=self.quest_report_path)
        cat_mgr.ingest_help_entry(
            "SLIME PURGE",
            (
                "Slime Purge\n"
                "Slay a moss slime within Sunvale.\n\n"
                "Suggested Level : 20\n"
                "Difficulty      : Easy\n"
                "Quest Points    : Good\n"
                "Mobiles         : Easy\n"
                "Puzzle          : None\n"
                "Equipment       : Poor\n"
            ),
        )
        cat_mgr.ingest_help_entry(
            "ARCANE CHESS",
            (
                "Arcane Chess\n"
                "Navigate the wizard spire in Sunvale.\n\n"
                "Suggested Level : 50\n"
                "Difficulty      : Hard\n"
                "Quest Points    : Excellent\n"
                "Mobiles         : Medium\n"
                "Puzzle          : Hard (\"Solve a teleporter chess maze.\")\n"
                "Equipment       : Good\n"
            ),
        )

        self.db.update_character_vitals(
            char_name="Alden",
            class_name="Mage",
            level=100,
            glory=250,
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
            if cmd.startswith("cast 'identify'"):
                return [
                    "Object 'a glowing amulet' is type armor, extra flags glow.",
                    "Weight 1, value 500, level 20.",
                    "Affects hit roll by 2.",
                ]
            if cmd == "consider beetle":
                return ["A dusty beetle is level 12 and looks like an easy kill."]
            if cmd == "look beetle":
                return [
                    "A dusty beetle scuttles over the cobbles.",
                    "a dusty beetle is using:",
                    "<worn on body>      a chitin carapace",
                ]
            if cmd == "list":
                return [
                    "[Lv Price Qty] Item",
                    "[10   100 ---] a healing potion",
                ]
            if cmd == "east":
                if current_rk == r_town:
                    current_rk = r_field
                    self.db.update_character_vitals(
                        room_vnum=1001, room_title="Sunvale Meadow", room_area="Sunvale", room_key=r_field
                    )
                    mapper.current_room_key = r_field
                    return ["Sunvale Meadow", "a moss slime", "[Exits: east west]"]
                elif current_rk == r_field:
                    current_rk = r_cavern
                    self.db.update_character_vitals(
                        room_vnum=2000, room_title="Crystal Gate", room_area="Crystal Caverns", room_key=r_cavern
                    )
                    mapper.current_room_key = r_cavern
                    self.db.upsert_room(2000, "Crystal Gate", "Crystal Caverns", visited=True)
                    self.db.upsert_room_exit(r_field, "east", to_room_key=r_cavern, to_vnum=2000, verified=True)
                    self.db.upsert_room_exit(r_cavern, "west", to_room_key=r_field, to_vnum=1001, verified=True)
                    return ["Crystal Gate", "[Exits: west]"]
            if cmd == "west":
                if current_rk == r_cavern:
                    current_rk = r_field
                    self.db.update_character_vitals(
                        room_vnum=1001, room_title="Sunvale Meadow", room_area="Sunvale", room_key=r_field
                    )
                    mapper.current_room_key = r_field
                    return ["Sunvale Meadow", "a moss slime", "[Exits: east west]"]
                elif current_rk == r_field:
                    current_rk = r_town
                    self.db.update_character_vitals(
                        room_vnum=1000, room_title="Sunvale Plaza", room_area="Sunvale", room_key=r_town
                    )
                    mapper.current_room_key = r_town
                    return ["Sunvale Plaza", "a dusty beetle", "[Exits: east]"]
            if cmd in ("kill slime", "kill moss"):
                self.db.update_character_vitals(in_combat=False)
                self.db.record_kill("a moss slime", r_field, 1001, "Sunvale", 120, time_to_kill_sec=2.0)
                return ["a moss slime is DEAD!!", "You receive 120 experience points."]
            if cmd in ("kill beetle",):
                self.db.update_character_vitals(in_combat=False)
                self.db.record_kill("a dusty beetle", r_town, 1000, "Sunvale", 100, time_to_kill_sec=2.0)
                return ["a dusty beetle is DEAD!!", "You receive 100 experience points."]
            if cmd == "look":
                if current_rk == r_town:
                    return ["Sunvale Plaza", "a dusty beetle", "[Exits: east]"]
                if current_rk == r_field:
                    return ["Sunvale Meadow", "a moss slime", "[Exits: east west]"]
                return ["Crystal Gate", "[Exits: west]"]
            return ["Ok."]

        cfg = BotConfig(mastery_report_path=str(self.report_path), max_mortal_level=100)
        gate = CommandGate(self.db, transport, clock=self.clock)
        surv = SurvivalPlanner(self.db, gate, clock=self.clock)
        combat = CombatEngine(self.db, gate, surv, clock=self.clock)
        skills = SkillsManager(self.db, gate, surv)
        equip = EquipmentManager(self.db, gate, surv, clock=self.clock)
        cat = CatalogueManager(self.db, gate, surv, clock=self.clock)
        mapper = WorldMapper(self.db, gate, mirror_to_mudlet=False)
        mapper.current_room_key = r_town
        bosses = BossEngine(self.db, gate, surv, clock=self.clock)
        area_readiness = AreaReadinessManager(self.db, bosses=bosses, survival=surv)
        hunting = HuntingManager(self.db, gate, bosses=bosses, combat=combat, skills=skills, area_readiness=area_readiness)
        ra = RunAnalyzer(self.db)
        learning = LearningEngine(
            self.db,
            report_path=self.progress_path,
            knowledge_report_path=self.knowledge_path,
            equipment=equip,
            bosses=bosses,
            clock=self.clock,
        )
        qm = QuestManager(
            self.db,
            gate,
            surv,
            learning=learning,
            catalogue=cat_mgr,
            combat=combat,
            skills=skills,
            bosses=bosses,
            quest_report_path=str(self.quest_report_path),
        )
        mastery = MasteryCoordinator(
            self.db,
            config=cfg,
            report_path=self.report_path,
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
            mastery=mastery,
            clock=self.clock,
        )
        orch.start("#botstart")

        observed_actions: list[str] = []
        for _ in range(15):
            st = self.db.get_character_state()
            p = planner.plan_next_task(st)
            act = (p.metadata or {}).get("action") or p.task_type
            observed_actions.append(str(act))
            res = asyncio.run(orch.step_once())
            self.assertTrue(res["executed"])
            self.clock.advance(20.0)
            m_now = mastery.compute_mastery_metrics()
            if (
                m_now["identify_queue_pending"] == 0
                and m_now["areas_reached"] == 2
                and m_now["rooms_unverified_safe_frontiers"] == 0
                and m_now["shops_catalogued"] == 1
                and m_now["quests_completed"] >= 1
                and m_now["mobs_with_3plus_kills"] >= 2
            ):
                break

        # Verify expected completionist sweep phases were executed without touching guards or shopkeepers
        self.assertIn("mastery_drain_identify", observed_actions)
        self.assertIn("mastery_inspect_mob", observed_actions)
        self.assertIn("mastery_catalogue_shop", observed_actions)
        self.assertIn("mastery_frontier", observed_actions)
        self.assertIn("mastery_quest", observed_actions)
        self.assertIn("mastery_farm_mob_drops", observed_actions)
        self.assertFalse(any("cityguard" in c.lower() or "alchemist" in c.lower() for c in sent if c.startswith("kill")))

        # Trigger periodic report write and verify mastery_report.txt + knowledge_report.txt + snapshots
        self.clock.advance(2000.0)
        learning.maybe_write_progress_report(task="mastery", reason="test_periodic")
        self.assertTrue(self.report_path.exists())
        report_txt = self.report_path.read_text(encoding="utf-8")
        metrics = mastery.compute_mastery_metrics()

        self.assertIn("Level: 100 / 100", report_txt)
        self.assertIn("Glory Balance: 250", report_txt)
        self.assertIn("Glory Shop", report_txt)
        self.assertIn(f"areas_explored: {metrics['areas_explored_pct']:.2f}% (2/2 known areas reached)", report_txt)
        self.assertIn(f"rooms_frontier_clear: {metrics['rooms_frontier_clear_pct']:.2f}%", report_txt)
        self.assertIn("shops_catalogued: 100.00% (1/1", report_txt)
        self.assertIn("quests_completed: 100.00% (1/1 solvable completed; needs_review_or_unsolvable=1)", report_txt)
        self.assertEqual(metrics["identify_queue_pending"], 0)
        self.assertGreaterEqual(metrics["mobs_with_equipment_inspected"], 4)
        self.assertGreaterEqual(metrics["mobs_with_3plus_kills"], 2)

        # Verify knowledge report includes Mastery Coverage Summary
        k_txt = self.knowledge_path.read_text(encoding="utf-8")
        self.assertIn("=== Mastery Coverage Summary ===", k_txt)

        # Verify RunAnalyzer pruning never deletes permanent mastery_snapshots
        before_snaps = self.db.get_mastery_snapshots(limit=50)
        self.assertGreaterEqual(len(before_snaps), 1)
        ra.prune_transient_logs()
        after_snaps = self.db.get_mastery_snapshots(limit=50)
        self.assertEqual(len(after_snaps), len(before_snaps))
        self.assertIsNotNone(self.db.get_class_kv("mastery_metrics"))
        self.db.update_character_vitals(class_name="Ranger", level=1)
        self.assertIsNone(self.db.get_class_kv("mastery_metrics"))

        # A remort class starts with no first-class personal kill-coverage credit.
        self.db.update_character_vitals(class_name="Ranger", level=1)
        remort_metrics = mastery.compute_mastery_metrics()
        self.assertEqual(remort_metrics["mobs_with_3plus_kills"], 0)

    def test_survival_gates_still_beat_endgame_and_midlevel_fallback_works(self) -> None:
        r_town = self.db.upsert_room(1000, "Sunvale Plaza", "Sunvale", visited=True)
        self.db.upsert_shop("Old Alchemist", r_town, 1000, "Sunvale", raw_list_text="")
        self.db.update_character_vitals(
            char_name="Alden",
            class_name="Mage",
            level=100,
            hp_cur=900,
            hp_max=900,
            resource_type="m",
            resource_cur=500,
            resource_max=500,
            inventory_count=1,
            carrying_max=30,
            weight_cur=10,
            weight_max=300,
            practice_points=0,
            room_vnum=1000,
            room_title="Sunvale Plaza",
            room_area="Sunvale",
            room_key=r_town,
        )

        gate = CommandGate(self.db, lambda _c: asyncio.sleep(0, result=[]), clock=self.clock)
        surv = SurvivalPlanner(self.db, gate, clock=self.clock)
        combat = CombatEngine(self.db, gate, surv, clock=self.clock)
        skills = SkillsManager(self.db, gate, surv)
        equip = EquipmentManager(self.db, gate, surv, clock=self.clock)
        cat = CatalogueManager(self.db, gate, surv, clock=self.clock)
        mastery = MasteryCoordinator(self.db, report_path=self.report_path, catalogue=cat, survival=surv, gate=gate)
        planner = TaskPlanner(self.db, surv, combat, skills, equip, catalogue=None, mastery=mastery)

        # Even at Lv 100, corpse recovery STILL beats mastery tasks
        surv.start_corpse_timer(room_vnum=999, room_key="999::Crypt::Crypt")
        p_corpse = planner.plan_next_task(self.db.get_character_state())
        self.assertEqual(p_corpse.task_type, "corpse_recovery")
        self.db.set_kv("corpse_recovery", None)

        # Below Lv 100 when no urgent needs/hunting targets exist, planner falls back to completionist sweep
        self.db.update_character_vitals(level=45)
        p_mid = planner.plan_next_task(self.db.get_character_state())
        self.assertEqual(p_mid.task_type, "mastery")
        self.assertEqual(p_mid.metadata.get("action"), "mastery_catalogue_shop")


if __name__ == "__main__":
    unittest.main()
