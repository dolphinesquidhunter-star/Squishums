import asyncio
import json
import tempfile
import unittest
from pathlib import Path

from dod_bot_pkg.combat import CombatEngine
from dod_bot_pkg.command_gate import CommandGate
from dod_bot_pkg.db import BotDatabase
from dod_bot_pkg.equipment import EquipmentManager
from dod_bot_pkg.mapper import WorldMapper
from dod_bot_pkg.planner import TaskPlanner
from dod_bot_pkg.quests import QuestManager
from dod_bot_pkg.skills import SkillsManager
from dod_bot_pkg.survival import SurvivalPlanner


class FakeClock:
    def __init__(self, t: float = 10000.0) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t

    def advance(self, sec: float) -> None:
        self.t += sec


class TestQuestManager(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "quests.db"
        self.db = BotDatabase(self.db_path)
        self.clock = FakeClock()

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def test_yigos_quest_parses_routes_with_hidden_discovery_and_survives_restart(self) -> None:
        self.db.upsert_area(
            "Hobgoblin Keep",
            "{ 1 10} Builder Hobgoblin Keep",
            level_range="1-10",
            rec_min_level=1,
            rec_max_level=10,
        )
        r_gate = self.db.upsert_room(3001, "Keep Entrance", "Hobgoblin Keep")
        r_hall = self.db.upsert_room(3002, "Guard Hall", "Hobgoblin Keep")
        r_throne = self.db.upsert_room(3003, "Commander's Sanctum", "Hobgoblin Keep")
        self.db.upsert_room_exit(r_gate, "north", to_room_key=r_hall, to_vnum=3002, verified=True)
        self.db.upsert_room_exit(
            r_hall,
            "east",
            to_room_key=r_throne,
            to_vnum=3003,
            is_secret=True,
            discover_command="pull torch",
            verified=True,
        )
        self.db.record_secret_discovery(
            r_hall,
            "lever",
            "pull torch",
            "A hidden stone panel slides open to the east!",
            discovered_exit_dir="east",
        )
        self.db.upsert_mob("Yigos, the Hobgoblin commander", aggro=False, mob_alignment="evil")
        self.db.record_mob_spawn("Yigos, the Hobgoblin commander", r_throne, 3003, "Hobgoblin Keep")

        self.db.update_character_vitals(
            char_name="Alden",
            race="Human",
            class_name="Warrior",
            level=5,
            hp_cur=120,
            hp_max=120,
            resource_type="m",
            resource_cur=50,
            resource_max=50,
            alignment=100,
            room_vnum=3001,
            room_title="Keep Entrance",
            room_area="Hobgoblin Keep",
            room_key=r_gate,
            practice_points=0,
        )

        sent: list[str] = []

        async def transport(cmd: str) -> list[str]:
            sent.append(cmd)
            if cmd == "help quests":
                return [
                    "QUESTS",
                    "Syntax: quests",
                    "Displays your active and completed quests.",
                ]
            if cmd == "quests":
                return [
                    "Current Quests:",
                    "1. Find and slay Yigos, the Hobgoblin commander within the Hobgoblin Keep",
                ]
            if cmd == "north":
                self.db.update_character_vitals(room_vnum=3002, room_key=r_hall)
                return ["Guard Hall", "Torches line the stone wall.", "[Exits: south]"]
            if cmd == "pull torch":
                return ["A hidden stone panel slides open to the east!"]
            if cmd == "east":
                self.db.update_character_vitals(room_vnum=3003, room_key=r_throne)
                return [
                    "Commander's Sanctum",
                    "Yigos, the Hobgoblin commander stands before a war table.",
                    "[Exits: west]",
                ]
            if cmd == "kill yigos":
                return [
                    "You cleave Yigos, the Hobgoblin commander!",
                    "Yigos, the Hobgoblin commander is DEAD!!",
                    "You have completed the quest! Reward: 1000 exp and 250 gold.",
                ]
            return []

        gate = CommandGate(self.db, transport, clock=self.clock)
        surv = SurvivalPlanner(self.db, gate, clock=self.clock)
        mapper = WorldMapper(self.db, gate, mirror_to_mudlet=False)
        qm = QuestManager(self.db, gate, surv)

        quests_parsed = asyncio.run(qm.refresh_quests())
        self.assertEqual(len(quests_parsed), 1)
        qrow = self.db.get_quest("Find and slay Yigos, the Hobgoblin commander within the Hobgoblin Keep")
        self.assertIsNotNone(qrow)
        self.assertEqual(qrow["target_mob"], "Yigos")
        self.assertEqual(qrow["target_area"], "Hobgoblin Keep")
        self.assertEqual(qrow["objective_type"], "slay")
        req = json.loads(qrow["requirements_json"])
        self.assertEqual(req["target_mob"], "Yigos")
        self.assertEqual(req["area"] if "area" in req else req["target_area"], "Hobgoblin Keep")

        res = asyncio.run(qm.run_quest_step(mapper=mapper))
        self.assertTrue(res["executed"])
        self.assertTrue(res["completed"])
        self.assertIn("help quests", sent)
        self.assertIn("quests", sent)
        self.assertIn("north", sent)
        self.assertIn("pull torch", sent)
        self.assertIn("east", sent)
        self.assertIn("kill yigos", sent)

        # Verify status & rewards survive DB close/restart
        self.db.close()
        reopened_db = BotDatabase(self.db_path)
        try:
            gate2 = CommandGate(reopened_db, transport, clock=self.clock)
            surv2 = SurvivalPlanner(reopened_db, gate2, clock=self.clock)
            qm2 = QuestManager(reopened_db, gate2, surv2)
            persisted = reopened_db.get_quest(
                "Find and slay Yigos, the Hobgoblin commander within the Hobgoblin Keep"
            )
            self.assertIsNotNone(persisted)
            self.assertEqual(persisted["status"], "completed")
            self.assertIn("250 gold", persisted["rewards_text"])
            self.assertIsNone(qm2.get_next_eligible_quest())
        finally:
            reopened_db.close()
            # Re-open self.db so tearDown closes cleanly
            self.db = BotDatabase(self.db_path)

    def test_failing_quest_command_never_sent_more_than_3_times_and_falls_back(self) -> None:
        self.db.update_character_vitals(
            char_name="Alden", class_name="Warrior", level=5, hp_cur=100, hp_max=100, room_vnum=3001
        )
        self.db.save_command_capture("help quests", "help quests", "Syntax: quests")
        self.db.upsert_help_topic("QUESTS", 0, ["QUESTS"], "QUESTS", body_plain="Syntax: quests")

        sent: list[str] = []

        async def transport(cmd: str) -> list[str]:
            sent.append(cmd)
            if cmd == "kill phantom":
                return ["They aren't here."]
            if cmd == "kill goblin":
                return ["a goblin is DEAD!!", "You have completed the quest! Reward: 100 gold."]
            return []

        gate = CommandGate(self.db, transport, clock=self.clock)
        surv = SurvivalPlanner(self.db, gate, clock=self.clock)
        qm = QuestManager(self.db, gate, surv)

        qm.parse_quests_output(
            [
                "1. Slay Phantom within Haunted Crypt",
                "2. Slay Goblin within Midgaard",
            ]
        )

        # Call repeatedly across 6 steps; 'kill phantom' must NEVER be sent >3 times (in fact 1 fail hits cooldown,
        # and even across cooldown advances max retries stays <= 3 before moving to Goblin!)
        for _ in range(5):
            self.clock.advance(1.0)
            asyncio.run(qm.run_quest_step())

        phantom_kills = [c for c in sent if c == "kill phantom"]
        self.assertLessEqual(len(phantom_kills), 3)
        self.assertIn("kill goblin", sent)
        goblin_q = self.db.get_quest("Slay Goblin within Midgaard")
        self.assertEqual(goblin_q["status"], "completed")

    def test_planner_picks_quest_only_after_survival_training_and_equipment_are_satisfied(self) -> None:
        self.db.upsert_area("Hobgoblin Keep", "{ 1 10} Builder Hobgoblin Keep", level_range="1-10", rec_min_level=1, rec_max_level=10)
        self.db.update_character_vitals(
            char_name="Malakor",
            race="Demon",
            class_name="Demon",
            level=10,
            hp_cur=200,
            hp_max=200,
            resource_type="bp",
            resource_cur=80,
            resource_max=100,
            alignment=-500,
            inventory_count=2,
            carrying_max=20,
            weight_cur=10,
            weight_max=200,
            practice_points=2,
        )
        self.db.upsert_skill("Demon", "Spell", 5, "bloodburn", 95)

        gate = CommandGate(self.db, lambda c: asyncio.sleep(0, result=[]), clock=self.clock)
        surv = SurvivalPlanner(self.db, gate, clock=self.clock, bp_safety_buffer=15)
        combat = CombatEngine(self.db, gate, surv, clock=self.clock)
        skills = SkillsManager(self.db, gate, surv)
        equip = EquipmentManager(self.db, gate, surv)
        qm = QuestManager(self.db, gate, surv)
        qm.parse_quests_output(
            ["Find and slay Yigos, the Hobgoblin commander within the Hobgoblin Keep"]
        )
        planner = TaskPlanner(self.db, surv, combat, skills, equip, quests=qm)

        # 1. Survival blocked (corpse timer) -> corpse_recovery wins
        surv.start_corpse_timer(room_vnum=3001, room_key="3001::Keep Entrance::Hobgoblin Keep")
        self.assertEqual(planner.plan_next_task(self.db.get_character_state()).task_type, "corpse_recovery")
        self.db.set_kv("corpse_recovery", None)

        # 2. Training pending (unlocked bloodburn @ 0% with 2 practice points) -> training wins
        self.assertEqual(planner.plan_next_task(self.db.get_character_state()).task_type, "training")

        # Mark training satisfied
        self.db.upsert_character_skill(
            char_name="Malakor",
            class_name="Demon",
            skill_type="Spell",
            skill_name="bloodburn",
            unlocked_level=5,
            current_pct=95,
            adept_pct=95,
            category="combat",
        )
        self.db.update_character_vitals(practice_points=0)

        # 3. Equipment pending (flagged unidentified item while identify-capable) -> equipment wins
        self.db.set_kv("book_of_the_lands_verified", {"command": "read lands"})
        self.db.set_kv("unidentified_items_flagged", ["glowing helm"])
        self.assertEqual(planner.plan_next_task(self.db.get_character_state()).task_type, "equipment")
        self.db.set_kv("unidentified_items_flagged", [])
        self.db.set_kv("book_of_the_lands_verified", None)

        # 4. Survival, training, AND equipment satisfied -> quest is now chosen!
        plan = planner.plan_next_task(self.db.get_character_state())
        self.assertEqual(plan.task_type, "quest")
        self.assertIn("Yigos", plan.target)

        # 5. Alignment out of range blocks quest cleanly (no quest chosen when alignment breaks rule)
        self.db.update_character_vitals(alignment=900)  # Evil Demon cannot do quest while good!
        self.db.conn.execute(
            """
            INSERT OR REPLACE INTO alignment_rules (scope_type, scope_name, min_align, max_align, source_help_topic, updated_at)
            VALUES ('class', 'Demon', -1000, -350, 'DEMON', 'now')
            """
        )
        self.db.conn.commit()
        plan_bad_align = planner.plan_next_task(self.db.get_character_state())
        self.assertNotEqual(plan_bad_align.task_type, "quest")


if __name__ == "__main__":
    unittest.main()
