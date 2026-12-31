import asyncio
import tempfile
import unittest
from pathlib import Path

from dod_bot_pkg.command_gate import CommandGate
from dod_bot_pkg.db import BotDatabase
from dod_bot_pkg.learning import LearningEngine
from dod_bot_pkg.mapper import WorldMapper
from dod_bot_pkg.quests import QuestManager
from dod_bot_pkg.survival import SurvivalPlanner


class FakeClock:
    def __init__(self, t: float = 20000.0) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t

    def advance(self, sec: float) -> None:
        self.t += sec


class TestQuestSolverPart2(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "solver.db"
        self.db = BotDatabase(self.db_path)
        self.clock = FakeClock()

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def test_classify_and_extract_all_quest_types_from_saved_samples(self) -> None:
        gate = CommandGate(self.db, lambda c: asyncio.sleep(0, result=[]), clock=self.clock)
        surv = SurvivalPlanner(self.db, gate, clock=self.clock)
        qm = QuestManager(self.db, gate, surv)

        samples = [
            (
                "Slay Captain Vex within Shadow Keep for 1500 exp and 5 qp.",
                "kill_mob",
                {"mob": "Captain Vex", "area": "Shadow Keep"},
            ),
            (
                "Kill 5 goblin scouts within Goblin Caves.",
                "kill_n_mobs",
                {"count": 5, "mob": "goblin scouts", "area": "Goblin Caves"},
            ),
            (
                "Retrieve the silver chalice from Dark Priest within Shadow Temple.",
                "fetch_item",
                {"item": "silver chalice", "mob": "Dark Priest", "area": "Shadow Temple"},
            ),
            (
                "Deliver the sealed letter to Mayor Aldric in Midgaard.",
                "deliver_item",
                {"item": "sealed letter", "npc": "Mayor Aldric", "area": "Midgaard"},
            ),
            (
                "Visit the Crystal Altar within Starlight Spire.",
                "visit_location",
                {"room": "Crystal Altar", "area": "Starlight Spire"},
            ),
            (
                "Speak 'dawn rises' to the Elder Mage in High Tower.",
                "speak_phrase",
                {"phrase": "dawn rises", "npc": "Elder Mage", "area": "High Tower"},
            ),
            (
                "Collect 4 wolf pelts from timber wolves in Pine Forest.",
                "collect_items",
                {"count": 4, "item": "wolf pelts", "mob": "timber wolves", "area": "Pine Forest"},
            ),
            (
                "Decipher the silent astral omen beneath moonless stars.",
                "other",
                {},
            ),
        ]

        for text, expected_type, expected_entities in samples:
            res = qm.classify_and_extract_quest(text)
            self.assertEqual(res["quest_type"], expected_type, msg=f"Failed type for: {text}")
            for k, v in expected_entities.items():
                self.assertEqual(res["entities"][k], v, msg=f"Failed entity {k} for: {text}")
            if expected_type == "other":
                self.assertTrue(res["needs_review"])
            else:
                self.assertFalse(res["needs_review"])

        # Data-driven extensibility: add a custom pattern directly into `quest_patterns` without code changes
        self.db.upsert_quest_pattern(
            quest_type="visit_location",
            pattern_regex=r"\bpatrol\s+(?P<room>[A-Za-z0-9' -]{2,40}?)\s+in\s+(?P<area>[A-Z][A-Za-z0-9' -]{2,40})\b",
            entity_groups={"room": "room", "area": "area"},
            source_help_keyword="custom_table",
            priority=5,
        )
        custom_res = qm.classify_and_extract_quest("Patrol the Outer Gate in Midgaard.")
        self.assertEqual(custom_res["quest_type"], "visit_location")
        self.assertEqual(custom_res["entities"]["room"], "the Outer Gate")
        self.assertEqual(custom_res["entities"]["area"], "Midgaard")

    def test_solve_deliver_speak_visit_and_kill_n_mobs_and_record_learning(self) -> None:
        self.db.upsert_area("Midgaard", "{ 1 20} Diku Midgaard", level_range="1-20", rec_min_level=1, rec_max_level=20)
        r_sq = self.db.upsert_room(5001, "Town Square", "Midgaard")
        r_mayor = self.db.upsert_room(5002, "Mayor's Office", "Midgaard")
        r_altar = self.db.upsert_room(5003, "Crystal Altar", "Midgaard")
        self.db.upsert_room_exit(r_sq, "north", to_room_key=r_mayor, to_vnum=5002, verified=True)
        self.db.upsert_room_exit(r_mayor, "south", to_room_key=r_sq, to_vnum=5001, verified=True)
        self.db.upsert_room_exit(r_sq, "east", to_room_key=r_altar, to_vnum=5003, verified=True)
        self.db.upsert_room_exit(r_altar, "west", to_room_key=r_sq, to_vnum=5001, verified=True)

        self.db.record_mob_spawn("Mayor Aldric", r_mayor, 5002, "Midgaard")
        self.db.record_mob_spawn("goblin scout", r_sq, 5001, "Midgaard")
        self.db.upsert_mob("Captain Vex", aggro=False, mob_level=20)
        self.db.record_mob_spawn("Captain Vex", r_sq, 5001, "Midgaard")
        self.db.upsert_help_topic("QUESTS", 0, ["QUESTS"], "QUESTS", body_plain="Syntax: quests")

        self.db.update_character_vitals(
            char_name="Alden",
            class_name="Warrior",
            level=25,
            hp_cur=250,
            hp_max=250,
            resource_type="m",
            resource_cur=100,
            resource_max=100,
            room_vnum=5001,
            room_title="Town Square",
            room_area="Midgaard",
            room_key=r_sq,
        )

        sent: list[str] = []
        goblin_kills = {"n": 0}

        async def transport(cmd: str) -> list[str]:
            sent.append(cmd)
            if cmd == "north":
                self.db.update_character_vitals(room_vnum=5002, room_key=r_mayor, room_title="Mayor's Office")
                return ["Mayor's Office", "Mayor Aldric is here.", "[Exits: south]"]
            if cmd == "south":
                self.db.update_character_vitals(room_vnum=5001, room_key=r_sq, room_title="Town Square")
                return ["Town Square", "[Exits: north east]"]
            if cmd == "east":
                self.db.update_character_vitals(room_vnum=5003, room_key=r_altar, room_title="Crystal Altar")
                return ["Crystal Altar", "A luminous crystal hums gently.", "[Exits: west]"]
            if cmd == "west":
                self.db.update_character_vitals(room_vnum=5001, room_key=r_sq, room_title="Town Square")
                return ["Town Square", "[Exits: north east]"]
            if cmd == "give letter aldric":
                return [
                    "You give the sealed letter to Mayor Aldric.",
                    "You have completed the quest! Reward: 1200 exp and 4 qp.",
                ]
            if cmd == "say dawn rises":
                return [
                    "Mayor Aldric nods solemnly.",
                    "Quest completed! Reward: 800 exp and 2 qp.",
                ]
            if cmd == "kill scout":
                goblin_kills["n"] += 1
                if goblin_kills["n"] < 2:
                    return ["goblin scout is DEAD!!", "Quest progress: 1/2"]
                return ["goblin scout is DEAD!!", "Quest completed! Reward: 1000 exp and 3 qp."]
            if cmd == "kill vex":
                # An unrelated mob's death line must not advance Captain Vex's quest.
                return ["A goblin scout is DEAD!!"]
            return []

        gate = CommandGate(self.db, transport, clock=self.clock)
        surv = SurvivalPlanner(self.db, gate, clock=self.clock)
        learning = LearningEngine(self.db, clock=self.clock)
        mapper = WorldMapper(self.db, gate, mirror_to_mudlet=False)
        mapper.current_room_key = r_sq
        qm = QuestManager(self.db, gate, surv, learning=learning)

        qm.parse_quests_output([
            "1. Deliver the sealed letter to Mayor Aldric in Midgaard.",
            "2. Speak 'dawn rises' to Mayor Aldric in Midgaard.",
            "3. Visit the Crystal Altar in Midgaard.",
            "4. Kill 2 goblin scout in Midgaard.",
        ])

        # 1. Deliver item -> navigates north, runs give letter aldric
        r1 = asyncio.run(qm.run_quest_step(target_quest="Deliver the sealed letter to Mayor Aldric in Midgaard", mapper=mapper))
        self.assertTrue(r1["completed"])
        self.assertIn("give letter aldric", sent)

        # 2. Speak phrase -> already in Mayor's office, runs say dawn rises
        r2 = asyncio.run(qm.run_quest_step(target_quest="Speak 'dawn rises' to Mayor Aldric in Midgaard", mapper=mapper))
        self.assertTrue(r2["completed"])
        self.assertIn("say dawn rises", sent)

        # 3. Visit location -> moves south -> east to Crystal Altar and completes
        r3 = asyncio.run(qm.run_quest_step(target_quest="Visit the Crystal Altar in Midgaard", mapper=mapper))
        self.assertTrue(r3["completed"])

        # 4. Kill 2 goblin scouts -> moves west to Town Square, kills 2x (advancing clock past gate spacing if needed)
        r4a = asyncio.run(qm.run_quest_step(target_quest="Kill 2 goblin scout in Midgaard", mapper=mapper))
        self.assertTrue(r4a["executed"])
        self.assertFalse(r4a["completed"])
        self.assertEqual(r4a["progress"], 1)
        self.clock.advance(5.0)
        r4b = asyncio.run(qm.run_quest_step(target_quest="Kill 2 goblin scout in Midgaard", mapper=mapper))
        self.assertTrue(r4b["completed"])
        self.assertEqual(r4b["progress"], 2)

        # A generic DEAD!! line for another mob is not proof that Captain Vex died.
        self.db.upsert_quest_record(
            name="Slay Captain Vex in Midgaard",
            raw_line="Slay Captain Vex in Midgaard.",
            status="pending",
            objective_type="mob",
            target_mob="Captain Vex",
            target_area="Midgaard",
            quest_type="kill_mob",
            requirements={
                "quest_type": "kill_mob",
                "target_mob": "Captain Vex",
                "target_count": 1,
            },
            steps=[{"step": "kill_mob", "target": "Captain Vex", "count": 1, "done": False}],
            current_step_index=0,
        )
        r5 = asyncio.run(
            qm.run_quest_step(target_quest="Slay Captain Vex in Midgaard", mapper=mapper)
        )
        self.assertTrue(r5["executed"])
        self.assertFalse(r5["completed"])
        self.assertEqual(r5["progress"], 0)
        vex_quest = self.db.get_quest("Slay Captain Vex in Midgaard")
        self.assertIsNotNone(vex_quest)
        self.assertEqual(vex_quest["status"], "in_progress")

        qmetrics = learning.get_quest_metrics()
        self.assertEqual(qmetrics["quests_completed"], 4)
        self.assertEqual(qmetrics["total_quest_xp"], 3000)
        self.assertEqual(qmetrics["total_quest_points"], 9)

    def test_unsolvable_quest_marks_needs_review_after_max_3_attempts(self) -> None:
        self.db.upsert_help_topic("QUESTS", 0, ["QUESTS"], "QUESTS", body_plain="Syntax: quests")
        self.db.update_character_vitals(char_name="Alden", class_name="Warrior", level=30, hp_cur=300, hp_max=300)

        sent: list[str] = []

        async def transport(cmd: str) -> list[str]:
            sent.append(cmd)
            return ["Nothing happens here."]

        gate = CommandGate(self.db, transport, clock=self.clock)
        surv = SurvivalPlanner(self.db, gate, clock=self.clock)
        qm = QuestManager(self.db, gate, surv)

        # Case A: unknown pattern -> immediately marked needs_review without looping
        self.db.upsert_quest_record(
            "Riddle of the Unseen Void",
            "Decipher the unseen void.",
            quest_type="other",
            requirements={"quest_type": "other"},
        )
        r_unk = asyncio.run(qm.run_quest_step(target_quest="Riddle of the Unseen Void"))
        self.assertFalse(r_unk["executed"])
        self.assertTrue(r_unk["needs_review"])

        # Case B: known type whose step repeatedly fails -> capped at <=3 attempts then marked needs_review
        qm.parse_quests_output(["1. Speak 'open sesame' to Ghostly Hermit in Lost Swamp."])
        for _ in range(6):
            self.clock.advance(1000.0)  # Even advancing past cooldowns!
            asyncio.run(qm.run_quest_step(target_quest="Speak 'open sesame' to Ghostly Hermit in Lost Swamp"))

        say_attempts = [c for c in sent if c == "say open sesame"]
        self.assertEqual(len(say_attempts), 3)

        review_list = qm.get_quests_needing_review()
        review_names = {r["name"] for r in review_list}
        self.assertIn("Riddle of the Unseen Void", review_names)
        self.assertIn("Speak 'open sesame' to Ghostly Hermit in Lost Swamp", review_names)

    def test_safety_skip_and_abandon_only_if_help_quests_confirms(self) -> None:
        self.db.upsert_area("Abyssal Pit", "{90 100} Elder Abyssal Pit", level_range="90-100", rec_min_level=90, rec_max_level=100)
        r_pit = self.db.upsert_room(9001, "Lava Rim", "Abyssal Pit")
        self.db.flag_room_dangerous(r_pit, "deadly_lava")
        self.db.update_character_vitals(
            char_name="Alden", class_name="Warrior", level=15, hp_cur=200, hp_max=200, alignment=0
        )

        sent: list[str] = []

        async def transport(cmd: str) -> list[str]:
            sent.append(cmd)
            return [f"OK: {cmd}"]

        # 1. When `help quests` does NOT confirm abandon/refuse -> skips without sending abandon/refuse
        self.db.upsert_help_topic("QUESTS", 0, ["QUESTS"], "QUESTS", body_plain="Syntax: quests\nShows active quests.")
        gate = CommandGate(self.db, transport, clock=self.clock)
        surv = SurvivalPlanner(self.db, gate, clock=self.clock)
        qm = QuestManager(self.db, gate, surv)
        qm.parse_quests_output(["1. Slay Abyss Lord within Abyssal Pit."])

        r_no_abandon = asyncio.run(qm.run_quest_step(target_quest="Slay Abyss Lord within Abyssal Pit"))
        self.assertFalse(r_no_abandon["executed"])
        self.assertTrue(r_no_abandon["skipped_locally"])
        self.assertNotIn("abandon", sent)
        self.assertNotIn("quest abandon", sent)

        # 2. When `help quests` explicitly confirms `quest abandon` -> uses it through CommandGate
        self.db.upsert_help_topic(
            "QUESTS",
            0,
            ["QUESTS"],
            "QUESTS",
            body_plain="Syntax: quests | quest abandon\nUse `quest abandon` to give up a quest.",
        )
        qm._quest_help_rules = {}
        self.db.update_quest_status("Slay Abyss Lord within Abyssal Pit", "pending")
        r_with_abandon = asyncio.run(qm.run_quest_step(target_quest="Slay Abyss Lord within Abyssal Pit"))
        self.assertFalse(r_with_abandon["executed"])
        self.assertTrue(r_with_abandon["abandoned"])
        self.assertIn("quest abandon", sent)


if __name__ == "__main__":
    unittest.main()
