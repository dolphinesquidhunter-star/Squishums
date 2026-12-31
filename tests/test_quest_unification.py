"""Offline replay tests for unified QuestCatalog + TaskPlanner + QuestManager + RiddleSolver workflows."""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

from dod_bot_pkg.bosses import BossEngine
from dod_bot_pkg.combat import CombatEngine
from dod_bot_pkg.command_gate import CommandGate
from dod_bot_pkg.db import BotDatabase
from dod_bot_pkg.equipment import EquipmentManager
from dod_bot_pkg.learning import LearningEngine
from dod_bot_pkg.mapper import WorldMapper
from dod_bot_pkg.orchestrator import BotOrchestrator
from dod_bot_pkg.planner import TaskPlanner
from dod_bot_pkg.quest_catalog import QuestCatalogManager, RiddleSolver, import_riddles_file_to_db
from dod_bot_pkg.quests import QuestManager
from dod_bot_pkg.skills import SkillsManager
from dod_bot_pkg.survival import SurvivalPlanner


class FakeClock:
    def __init__(self, now: float = 5000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, sec: float) -> None:
        self.now += sec


class TestQuestUnification(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "quest_unified.db"
        self.report_path = Path(self.tmp.name) / "quest_report.txt"
        self.db = BotDatabase(self.db_path)
        self.clock = FakeClock()

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def _seed_world_and_help(self) -> tuple[str, str]:
        self.db.upsert_help_topic(
            "QUESTS",
            0,
            ["QUESTS"],
            "QUESTS",
            body_plain=(
                "Syntax: quests\n"
                "Commands: quest request, quest info, quest time, quest complete, quest abandon, ask, pull, push, turn, say, give.\n"
            ),
        )
        self.db.upsert_area("Sunvale", "{15 40} Sunvale", level_range="15-40", rec_min_level=15, rec_max_level=40)
        r_town = self.db.upsert_room(100, "Sunvale Square", "Sunvale", description="A sunlit fountain.")
        r_shrine = self.db.upsert_room(
            101,
            "Sunken Shrine",
            "Sunvale",
            description="Mossy pillars surround a stone altar.",
        )
        self.db.upsert_room_exit(r_town, "east", to_room_key=r_shrine, to_vnum=101, verified=True)
        self.db.upsert_room_exit(r_shrine, "west", to_room_key=r_town, to_vnum=100, verified=True)
        self.db.upsert_mob("an elder acolyte", mob_level=22)
        self.db.record_mob_spawn("an elder acolyte", r_shrine, 101, "Sunvale")
        self.db.update_character_vitals(
            char_name="Alden",
            class_name="Warrior",
            level=25,
            hp_cur=400,
            hp_max=400,
            resource_type="m",
            resource_cur=150,
            resource_max=150,
            mv_cur=200,
            mv_max=200,
            inventory_count=2,
            carrying_max=25,
            weight_cur=20,
            weight_max=250,
            practice_points=0,
            room_vnum=100,
            room_title="Sunvale Square",
            room_area="Sunvale",
            room_key=r_town,
        )
        return r_town, r_shrine

    def test_catalog_quest_triggered_at_high_level_bottleneck_and_gear_goal(self) -> None:
        r_town, _r_shrine = self._seed_world_and_help()
        self.db.upsert_consumable(
            item_key="healing potion::potion::1::1",
            item_name="healing potion",
            keyword="potion",
            item_type="potion",
            role="healing",
            effects=["cure critical"],
            count=2,
            identified=True,
        )
        cat_mgr = QuestCatalogManager(self.db, report_path=self.report_path)
        cat_mgr.ingest_help_entry(
            "SUNKEN SHRINE",
            (
                "Sunken Shrine\n"
                "Slay an elder acolyte in Sunken Shrine within Sunvale.\n\n"
                "Suggested Level : 25\n"
                "Difficulty      : Medium\n"
                "Quest Points    : Excellent\n"
                "Mobiles         : Medium\n"
                "Puzzle          : None\n"
                "Equipment       : Excellent (\"Grants a radiant sunblade.\")\n"
            ),
        )
        # Also ingest an unsolvable quest at same level to confirm it is NEVER chosen
        cat_mgr.ingest_help_entry(
            "IMPOSSIBLE MAZE",
            (
                "Impossible Maze\n"
                "Visit Sunvale Square in Sunvale.\n\n"
                "Suggested Level : 25\n"
                "Difficulty      : Hard\n"
                "Quest Points    : Excellent\n"
                "Mobiles         : Easy\n"
                "Puzzle          : Hard (\"Solve a teleporter chess maze.\")\n"
                "Equipment       : Excellent\n"
            ),
        )

        sent: list[str] = []

        async def transport(cmd: str) -> list[str]:
            sent.append(cmd)
            if cmd == "east":
                self.db.update_character_vitals(room_vnum=101, room_title="Sunken Shrine", room_key="101::Sunken Shrine::Sunvale")
                return ["Sunken Shrine", "An elder acolyte is here.", "[Exits: west]"]
            if cmd == "kill acolyte":
                self.db.update_character_vitals(in_combat=False)
                return ["You slay an elder acolyte!", "an elder acolyte is DEAD!!", "Quest completed!"]
            return ["Ok."]

        gate = CommandGate(self.db, transport, clock=self.clock)
        surv = SurvivalPlanner(self.db, gate, clock=self.clock)
        combat = CombatEngine(self.db, gate, surv, clock=self.clock)
        skills = SkillsManager(self.db, gate, surv)
        equip = EquipmentManager(self.db, gate, surv)
        learning = LearningEngine(self.db, clock=self.clock)
        mapper = WorldMapper(self.db, gate, mirror_to_mudlet=False)
        mapper.current_room_key = r_town
        bosses = BossEngine(self.db, gate, surv, clock=self.clock)
        qm = QuestManager(
            self.db,
            gate,
            surv,
            learning=learning,
            catalogue=cat_mgr,
            combat=combat,
            skills=skills,
            bosses=bosses,
            quest_report_path=str(self.report_path),
        )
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
        )

        # 1. Below Lv 80 WITHOUT bottleneck or gear goal -> should NOT prioritize general catalog quest over active hunt
        self.db.set_kv("active_hunt_target", "plains wolf")
        p_hunt = planner.plan_next_task(self.db.get_character_state())
        self.assertEqual(p_hunt.task_type, "hunting")

        # 2. Below Lv 80 WITH a quest gear goal -> materializes Sunken Shrine (NOT Impossible Maze)
        self.db.replace_gear_want_list(
            [
                {
                    "item_name": "radiant sunblade",
                    "slot": "wield",
                    "score": 90.0,
                    "source_type": "quest",
                    "source_detail": "Sunken Shrine",
                }
            ]
        )
        p_gear = planner.plan_next_task(self.db.get_character_state())
        self.assertEqual(p_gear.task_type, "quest")
        self.assertEqual(p_gear.target, "Sunken Shrine")
        self.assertTrue(p_gear.metadata.get("reward_goal_match"))

        # Clear gear want & test bottleneck bypass below Lv 80
        self.db.conn.execute("DELETE FROM gear_want_list")
        self.db.conn.commit()
        self.db.update_quest_status("Sunken Shrine", "pending")
        self.db.upsert_level_xp_curve(level=24, xp_needed=10000, observed_xp_per_hour=50000.0)
        self.db.upsert_level_xp_curve(level=25, xp_needed=45000, observed_xp_per_hour=12000.0)
        self.db.update_character_vitals(xp_needed=45000)
        p_bn = planner.plan_next_task(self.db.get_character_state())
        self.assertEqual(p_bn.task_type, "quest")
        self.assertEqual(p_bn.target, "Sunken Shrine")
        self.assertTrue(p_bn.metadata.get("bottleneck_bypass"))

        # 3. Execute via BotOrchestrator -> travels east, kills acolyte, completes quest!
        self.db.update_character_vitals(level=85)
        orch = BotOrchestrator(
            db=self.db,
            gate=gate,
            survival=surv,
            combat=combat,
            skills=skills,
            equipment=equip,
            mapper=mapper,
            catalogue=None,
            planner=planner,
            quests=qm,
            learning=learning,
            bosses=bosses,
            clock=self.clock,
        )
        orch.start("#botstart")
        res = asyncio.run(orch.step_once())
        self.assertTrue(res["executed"])
        self.assertEqual(res["task"], "quest")
        self.assertIn("east", sent)
        self.assertIn("kill acolyte", sent)
        qrow = self.db.get_quest("Sunken Shrine")
        self.assertEqual(qrow["status"], "completed")
        self.assertIsNone(self.db.get_quest("Impossible Maze"))

    def test_questmaster_request_info_time_complete_and_scripted_actions(self) -> None:
        r_town, r_shrine = self._seed_world_and_help()
        sent: list[str] = []

        async def transport(cmd: str) -> list[str]:
            sent.append(cmd)
            if cmd == "quest request":
                return [
                    "Questmaster tells you, 'Slay an elder acolyte within Sunvale.'",
                    "You may find this foe in the vicinity of Sunken Shrine.",
                    "You have 18 minutes remaining to complete this quest.",
                ]
            if cmd == "quest info":
                return [
                    "Quest: Slay an elder acolyte in Sunvale",
                    "Room hint: Sunken Shrine",
                    "Time remaining: 17 minutes",
                ]
            if cmd == "quest time":
                return ["You have 16 minutes left for your current quest."]
            if cmd == "quest complete":
                return ["Questmaster congratulates you! You receive 25 quest points and 2000 gold!"]
            if cmd.startswith("ask keeper"):
                return ["The keeper whispers about the hidden altar."]
            if cmd == "pull lever":
                return ["You pull the bronze lever; a secret panel clicks open!"]
            return ["Ok."]

        gate = CommandGate(self.db, transport, clock=self.clock)
        surv = SurvivalPlanner(self.db, gate, clock=self.clock)
        learning = LearningEngine(self.db, clock=self.clock)
        mapper = WorldMapper(self.db, gate, mirror_to_mudlet=False)
        mapper.current_room_key = r_town
        qm = QuestManager(self.db, gate, surv, learning=learning, quest_report_path=str(self.report_path))

        req_res = asyncio.run(qm.request_questmaster_quest(room_key=r_town))
        self.assertTrue(req_res["accepted"])
        self.assertEqual(req_res["time_remaining"], 18)
        self.assertIn("Sunken Shrine", str(req_res.get("room_hint")))

        info_res = asyncio.run(qm.query_quest_info(quest_name=req_res["quest"]))
        self.assertTrue(info_res["ok"])
        self.assertEqual(info_res["time_remaining"], 17)

        time_res = asyncio.run(qm.query_quest_time(quest_name=req_res["quest"]))
        self.assertTrue(time_res["ok"])
        self.assertEqual(time_res["time_remaining"], 16)

        stored = self.db.get_quest(req_res["quest"])
        self.assertEqual(stored["time_remaining"], 16)
        self.assertEqual(stored["room_hint"], "Sunken Shrine")

        comp_res = asyncio.run(qm.complete_questmaster_quest(quest_name=req_res["quest"]))
        self.assertTrue(comp_res["completed"])
        self.assertEqual(self.db.get_quest(req_res["quest"])["status"], "completed")

        # Verify scripted ask & lever catalog quest step materialization and execution
        cat_mgr = QuestCatalogManager(self.db, report_path=self.report_path)
        cat_mgr.ingest_help_entry(
            "BRONZE VAULT",
            (
                "Bronze Vault\n"
                "Ask keeper about vault, then pull lever inside Sunken Shrine within Sunvale.\n\n"
                "Suggested Level : 20\n"
                "Difficulty      : Easy\n"
                "Quest Points    : Good\n"
                "Mobiles         : Easy\n"
                "Puzzle          : Low (\"secret lever\")\n"
                "Equipment       : Fair\n"
            ),
        )
        vault_entry = self.db.get_quest_catalog_entry("Bronze Vault")
        planned = qm.plan_catalog_quest(vault_entry, player_state=self.db.get_character_state())
        self.assertIsNotNone(planned)
        steps = json.loads(planned["steps_json"])
        step_names = [s["step"] for s in steps]
        self.assertIn("scripted_interaction", step_names)

        # Jump directly to shrine and execute scripted steps via run_quest_step
        self.db.update_character_vitals(room_key=r_shrine, room_vnum=101, room_title="Sunken Shrine")
        mapper.current_room_key = r_shrine
        asyncio.run(qm.run_quest_step(target_quest="Bronze Vault", mapper=mapper))
        self.assertTrue(any(c.startswith("ask keeper") for c in sent))

    def test_multi_round_quest_boss_combat_with_buffs_style_and_skills(self) -> None:
        r_town, r_shrine = self._seed_world_and_help()
        self.db.upsert_skill("Warrior", "skill", 1, "bash", 90)
        self.db.upsert_skill("Warrior", "spell", 1, "armor", 90)
        self.db.upsert_character_skill(
            char_name="Alden",
            class_name="Warrior",
            skill_type="skill",
            skill_name="bash",
            unlocked_level=1,
            current_pct=90,
            adept_pct=90,
            category="combat_offense",
        )
        self.db.upsert_character_skill(
            char_name="Alden",
            class_name="Warrior",
            skill_type="spell",
            skill_name="armor",
            unlocked_level=1,
            current_pct=90,
            adept_pct=90,
            category="buff",
        )
        self.db.upsert_help_topic(
            "STYLE",
            1,
            ["STYLE"],
            "STYLE",
            body_plain="Syntax: style <standard|aggressive|defensive|berserk|evasive>",
        )
        self.db.upsert_mob("Captain Gore", mob_level=28)
        self.db.upsert_mob_danger_stats(
            mob_name="Captain Gore",
            danger_score=80.0,
            max_burst=40,
            avg_dpr=15.0,
            deaths=0,
            is_boss=True,
        )
        self.db.record_mob_spawn("Captain Gore", r_shrine, 101, "Sunvale")
        self.db.update_character_vitals(room_key=r_shrine, room_vnum=101, room_title="Sunken Shrine")
        self.db.upsert_consumable(
            item_key="healing potion::potion::1::1",
            item_name="healing potion",
            keyword="potion",
            item_type="potion",
            role="healing",
            effects=["cure critical"],
            count=2,
            identified=True,
        )

        self.db.upsert_quest_record(
            "Slay Captain Gore",
            "Slay Captain Gore in Sunvale",
            status="pending",
            objective_type="slay",
            quest_type="kill_mob",
            target_mob="Captain Gore",
            target_area="Sunvale",
            source_type="catalog",
            steps=[
                {"step": "kill_target", "target": "Captain Gore", "count": 1, "progress": 0, "done": False}
            ],
        )

        sent: list[str] = []
        round_no = 0

        async def transport(cmd: str) -> list[str]:
            nonlocal round_no
            sent.append(cmd)
            if cmd == "style":
                return ["You are using a standard fighting style."]
            if cmd.startswith("style "):
                return [f"You switch to {cmd.split()[1]} style."]
            if cmd == "cast 'armor'":
                return ["You feel someone protecting you."]
            if cmd.startswith("kill ") or cmd.startswith("bash "):
                round_no += 1
                if round_no == 1:
                    self.db.update_character_vitals(in_combat=True, hp_cur=340)
                    return ["Captain Gore's slash hits you!"]
                self.db.update_character_vitals(in_combat=False, hp_cur=320)
                return ["Captain Gore is DEAD!!", "You receive 1200 experience points."]
            return ["Ok."]

        gate = CommandGate(self.db, transport, clock=self.clock)
        surv = SurvivalPlanner(self.db, gate, clock=self.clock)
        combat = CombatEngine(self.db, gate, surv, clock=self.clock)
        skills = SkillsManager(self.db, gate, surv)
        bosses = BossEngine(self.db, gate, surv, clock=self.clock)
        mapper = WorldMapper(self.db, gate, mirror_to_mudlet=False)
        mapper.current_room_key = r_shrine
        qm = QuestManager(self.db, gate, surv, combat=combat, skills=skills, bosses=bosses)

        res = asyncio.run(qm.run_quest_step(target_quest="Slay Captain Gore", mapper=mapper))
        self.assertTrue(res["executed"])
        self.assertEqual(self.db.get_quest("Slay Captain Gore")["status"], "completed")
        self.assertTrue(any(c.startswith("style ") for c in sent))
        self.assertGreaterEqual(round_no, 2)

    def test_lore_assisted_riddle_solver_3_attempt_cap_and_cli_import(self) -> None:
        r_town, r_shrine = self._seed_world_and_help()
        self.db.upsert_room(
            102,
            "Plaque Chamber",
            "Sunvale",
            description="A carved stone plaque reads: 'Only the word \"obsidian\" unlocks the starlit gate.'",
        )
        sent: list[str] = []

        async def transport(cmd: str) -> list[str]:
            sent.append(cmd)
            if cmd == "say obsidian":
                return ["The stone gate unlocks! Correct!"]
            return ["Wrong answer. Nothing happens."]

        gate = CommandGate(self.db, transport, clock=self.clock)
        solver = RiddleSolver(self.db, gate, pacing_delay_sec=0.0)
        res = asyncio.run(
            solver.solve_riddle(
                "Speak the single stone word that unlocks the starlit gate.",
                source="Starlit Gate",
                area="Sunvale",
                room_key=r_shrine,
            )
        )
        self.assertTrue(res["solved"])
        self.assertEqual(res["answer"], "obsidian")
        self.assertTrue(res["lore_matched"])
        self.assertEqual(sent, ["say obsidian"])

        # Unsolved riddle hits MAX_RIDDLE_ATTEMPTS=3 and marks needs_review
        sent.clear()
        hard_q = "Name whether emerald, sapphire, topaz, or garnet opens the vault."
        r_unsolved = asyncio.run(solver.solve_riddle(hard_q, source="Vault Door"))
        self.assertFalse(r_unsolved["solved"])
        self.assertTrue(r_unsolved["needs_review"])
        self.assertEqual(len(r_unsolved["attempts"]), 3)

        # CLI & import helper test
        riddle_file = Path(self.tmp.name) / "riddles.json"
        riddle_file.write_text(
            json.dumps([{"text": "What burns without wood?", "answer": "star", "source": "Sky Temple"}]),
            encoding="utf-8",
        )
        imp_res = import_riddles_file_to_db(self.db, riddle_file)
        self.assertEqual(imp_res["loaded"], 1)
        self.assertEqual(imp_res["with_answer"], 1)

        pipe_file = Path(self.tmp.name) / "riddles.txt"
        pipe_file.write_text("What echoes without lungs? | echo | Cavern\n", encoding="utf-8")
        cli_report = Path(self.tmp.name) / "cli_quest_report.txt"
        proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "dod_bot_pkg.quest_catalog",
                "--db",
                str(self.db_path),
                "--import-riddles",
                str(pipe_file),
                "--report",
                str(cli_report),
                "--list-review",
            ],
            check=True,
            capture_output=True,
            text=True,
        )
        self.assertIn("Vault Door", proc.stdout or "")
        self.assertIn("imported", proc.stdout or "")
        self.assertTrue(cli_report.exists())
        row_echo = self.db.get_riddle("What echoes without lungs?")
        self.assertIsNotNone(row_echo)
        self.assertEqual(row_echo["answer"], "echo")


    def test_questmaster_completion_rejects_unrelated_reward_or_congratulations_text(self) -> None:
        r_town, _ = self._seed_world_and_help()
        response = ["You receive 25 gold for your bravery."]

        async def transport(cmd: str) -> list[str]:
            if cmd == "quest request":
                return [
                    "Questmaster tells you, 'Slay an elder acolyte within Sunvale.'",
                    "You may find this foe in the vicinity of Sunken Shrine.",
                ]
            if cmd == "quest complete":
                return list(response)
            return ["Ok."]

        gate = CommandGate(self.db, transport, clock=self.clock)
        surv = SurvivalPlanner(self.db, gate, clock=self.clock)
        qm = QuestManager(self.db, gate, surv, quest_report_path=str(self.report_path))
        req = asyncio.run(qm.request_questmaster_quest(room_key=r_town))
        self.assertTrue(req["accepted"])
        quest_name = req["quest"]

        for weak_reply in (
            ["You receive 25 gold for your bravery."],
            ["Questmaster says a reward will be available later."],
            ["Congratulations on your progress!"],
        ):
            with self.subTest(reply=weak_reply):
                response[:] = weak_reply
                self.clock.advance(3600.0)
                result = asyncio.run(qm.complete_questmaster_quest(quest_name=quest_name))
                self.assertFalse(result["completed"])
                self.assertEqual(self.db.get_quest(quest_name)["status"], "in_progress")

        response[:] = ["Questmaster congratulates you! You receive 25 quest points and 2000 gold!"]
        self.clock.advance(3600.0)
        result = asyncio.run(qm.complete_questmaster_quest(quest_name=quest_name))
        self.assertTrue(result["completed"])
        self.assertEqual(self.db.get_quest(quest_name)["status"], "completed")



if __name__ == "__main__":
    unittest.main()
