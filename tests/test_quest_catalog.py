import asyncio
import json
import tempfile
import unittest
from pathlib import Path

from dod_bot_pkg.command_gate import CommandGate
from dod_bot_pkg.crawler import MasterCrawler
from dod_bot_pkg.db import BotDatabase
from dod_bot_pkg.parser import parse_hlist_block
from dod_bot_pkg.quest_catalog import QuestCatalogManager, RiddleSolver


ALIGN_THE_TOWERS_HELP = """\
Align the Towers

The towers on the northeast plains of Myrlith are glowing.
Someone needs to go align the towers and discover their secret.

Suggested Level : 20
Difficulty      : Medium
Quest Points    : Excellent
Mobiles         : Hard
Puzzle          : Hard ("You are required to solve a few challenging riddles.")
Overall         : Hard
Equipment       : Poor ("None of the equipment here should replace anything a level 20(minimum) player should already have.")
Author          : Korgon
"""

VALLEY_OF_THE_ROSE_CHRONICLE = """\
+-----------------------------------------------------------------------------+
| The chronicles of the DoD...                            Valley of the Rose  |
+-----------------------------------------------------------------------------+
| Near the River of Night and the Orborlon Mountains, far north of the city   |
| of Blackmoor, lies a valley where an ancient clan has destroyed the hope    |
| of the rose.                                                                |
+-----------------------------------------------------------------------------+
"""


class TestQuestCatalogAndRiddles(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "catalog.db"
        self.report_path = Path(self.tmp.name) / "quest_report.txt"
        self.db = BotDatabase(self.db_path)

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def test_hlist_footer_ignored_and_both_real_samples_parsed_into_catalog(self) -> None:
        # Seed known area/mob for Sample 1, leave Sample 2 unlinked to verify needs_review
        self.db.upsert_area("Plains of Myrlith", "{15 25} Korgon Plains of Myrlith", rec_min_level=15, rec_max_level=25)
        self.db.upsert_room(2010, "Northeast Plains of Myrlith", "Plains of Myrlith")
        self.db.update_character_vitals(char_name="Alden", class_name="Mage", level=25)

        hlist_lines = [
            "Help Topics in level range 0 to 100:",
            "  0 'ALIGN THE TOWERS' TOWERS",
            "  0 'VALLEY OF THE ROSE' ROSE",
            "  1 page found.",
            "225 pages found.",
        ]
        _, entries, unknown = parse_hlist_block(hlist_lines)
        self.assertEqual(unknown, [])
        self.assertEqual(len(entries), 2)
        self.assertNotIn("pages", [e["primary_keyword"].lower() for e in entries])

        async def transport(cmd: str) -> list[str]:
            if cmd == "help class":
                return ["0 Mage"]
            if cmd == "slist Mage":
                return ["Spell 1: armor (95%)"]
            if cmd.startswith("slist "):
                return ["You cannot view another class's skill list."]
            if cmd == "hlist 0 100":
                return hlist_lines
            if cmd == "help 'ALIGN THE TOWERS'":
                return ALIGN_THE_TOWERS_HELP.splitlines()
            if cmd == "help 'VALLEY OF THE ROSE'":
                return VALLEY_OF_THE_ROSE_CHRONICLE.splitlines()
            if cmd == "areas":
                return ["{15 25} Korgon Plains of Myrlith"]
            if cmd == "socials":
                return ["bow smile"]
            return ["None"]

        gate = CommandGate(self.db, transport)
        crawler = MasterCrawler(
            self.db,
            gate,
            is_stopped=lambda: False,
            quest_report_path=str(self.report_path),
        )
        summary = asyncio.run(crawler.run_full_crawl())
        self.assertFalse(self.db.has_help_topic("pages"))
        self.assertFalse(self.db.has_help_topic("page"))
        self.assertEqual(summary["quest_catalog"], 2)

        # Verify Real Sample 1: "Align the Towers"
        q1 = self.db.get_quest_catalog_entry("Align the Towers")
        self.assertIsNotNone(q1)
        self.assertEqual(q1["title"], "Align the Towers")
        self.assertEqual(q1["keyword"], "ALIGN THE TOWERS")
        self.assertEqual(
            q1["story_text"],
            "The towers on the northeast plains of Myrlith are glowing. Someone needs to go align the towers and discover their secret.",
        )
        self.assertEqual(q1["suggested_level"], 20)
        self.assertEqual(q1["difficulty"], "Medium")
        self.assertEqual(q1["quest_points_rating"], "Excellent")
        self.assertEqual(q1["mobiles_rating"], "Hard")
        self.assertEqual(q1["puzzle_rating"], "Hard")
        self.assertEqual(q1["puzzle_note"], "You are required to solve a few challenging riddles.")
        self.assertEqual(q1["overall_rating"], "Hard")
        self.assertEqual(q1["equipment_rating"], "Poor")
        self.assertEqual(
            q1["equipment_note"],
            "None of the equipment here should replace anything a level 20(minimum) player should already have.",
        )
        self.assertIn("Suggested Level : 20", q1["raw_text"])
        extra = json.loads(q1["extra_labels_json"])
        self.assertEqual(extra.get("Author"), "Korgon")
        self.assertEqual(q1["puzzle_type"], "riddle")
        self.assertEqual(q1["puzzle_solvable"], 1)
        # Linked to Plains of Myrlith -> needs_review == 0
        self.assertIn("Plains of Myrlith", json.loads(q1["linked_areas_json"]))
        self.assertEqual(q1["needs_review"], 0)

        # Verify rating_scale kept raw words with numeric ranks
        scale = {r["rating_word"]: r["numeric_rank"] for r in self.db.get_rating_scale()}
        self.assertEqual(set(scale.keys()), {"Medium", "Excellent", "Hard", "Poor"})
        self.assertLess(scale["Poor"], scale["Medium"])
        self.assertLess(scale["Medium"], scale["Hard"])
        self.assertLess(scale["Hard"], scale["Excellent"])

        # Verify Real Sample 2: "Valley of the Rose" chronicle
        q2 = self.db.get_quest_catalog_entry("Valley of the Rose")
        self.assertIsNotNone(q2)
        self.assertEqual(q2["title"], "Valley of the Rose")
        self.assertEqual(q2["entry_type"], "chronicle")
        self.assertIn("River of Night", q2["story_text"])
        self.assertIn("Orborlon Mountains", q2["story_text"])
        self.assertIn("Blackmoor", q2["story_text"])
        self.assertIn("ancient clan has destroyed the hope of the rose", q2["story_text"])
        self.assertIsNone(q2["suggested_level"])
        self.assertIsNone(q2["difficulty"])
        self.assertIsNone(q2["quest_points_rating"])
        # No matching area/room/mob in DB -> marked needs_review
        self.assertEqual(q2["needs_review"], 1)

        self.assertTrue(self.report_path.exists())
        report_txt = self.report_path.read_text(encoding="utf-8")
        self.assertIn("Catalog size: 2", report_txt)
        self.assertIn("Suggested Level 20:", report_txt)
        self.assertIn("Align the Towers", report_txt)
        self.assertIn("Valley of the Rose", report_txt)

    def test_quest_choice_picks_level_appropriate_high_value_and_avoids_unsolvable_puzzles(self) -> None:
        mgr = QuestCatalogManager(self.db, report_path=self.report_path)

        # 1. Way too low level (Level 2 vs L=22)
        mgr.ingest_help_entry(
            "SEWER RATS",
            "Sewer Rats\nKill giant rats beneath Midgaard.\n\nSuggested Level : 2\nDifficulty : Easy\nQuest Points : Good\nMobiles : Easy\nPuzzle : None\nEquipment : Poor\n",
        )
        # 2. Way too high level (Level 45 vs L=22)
        mgr.ingest_help_entry(
            "DRAGON LAIR",
            "Dragon Lair\nSlay the elder wyrm.\n\nSuggested Level : 45\nDifficulty : Deadly\nQuest Points : Excellent\nMobiles : Very Hard\nPuzzle : None\nEquipment : Excellent\n",
        )
        # 3. Level 20, Excellent QP, but UNSOLVABLE puzzle type (chess/teleporter maze)
        mgr.ingest_help_entry(
            "ARCANE CHESS MAZE",
            'Arcane Chess Maze\nNavigate the wizard spire.\n\nSuggested Level : 20\nDifficulty : Hard\nQuest Points : Excellent\nMobiles : Medium\nPuzzle : Hard ("Solve a 4D teleporter chess maze puzzle.")\nEquipment : Excellent\n',
        )
        # 4. Level 20, Good QP, Poor Equipment
        mgr.ingest_help_entry(
            "OLD KEEP",
            "Old Keep\nClear bandits from the old keep.\n\nSuggested Level : 20\nDifficulty : Medium\nQuest Points : Good\nMobiles : Medium\nPuzzle : None\nEquipment : Poor\n",
        )
        # 5. Level 20, Excellent QP, Hard Mobiles (within cap), Riddle puzzle (solvable!), Good Equipment
        mgr.ingest_help_entry(
            "SUNKEN SHRINE",
            'Sunken Shrine\nRecover the chalice of dawn.\n\nSuggested Level : 20\nDifficulty : Hard\nQuest Points : Excellent\nMobiles : Hard\nPuzzle : Medium ("Answer the sphinx riddle to unlock the shrine.")\nEquipment : Good\n',
        )

        # Level 22 bot wanting gear upgrades picks Sunken Shrine (level-appropriate, high QP, solvable riddle, good eq)
        choice = mgr.choose_catalog_quest({"level": 22}, gear_upgrades_wanted=True)
        self.assertIsNotNone(choice)
        self.assertEqual(choice["title"], "Sunken Shrine")

        # Verify Arcane Chess Maze was flagged unsolvable & shows up in quest_report.txt
        chess_row = self.db.get_quest_catalog_entry("Arcane Chess Maze")
        self.assertEqual(chess_row["puzzle_solvable"], 0)

        # If Sunken Shrine is marked completed and gear upgrades wanted, Excellent EQ beats Poor EQ at same level
        self.db.upsert_quest_record("Sunken Shrine", "Sunken Shrine", status="completed")
        mgr.ingest_help_entry(
            "SILVER FORGE",
            "Silver Forge\nAid the smiths of Silver Forge.\n\nSuggested Level : 20\nDifficulty : Medium\nQuest Points : Good\nMobiles : Medium\nPuzzle : None\nEquipment : Excellent\n",
        )
        choice2 = mgr.choose_catalog_quest({"level": 22}, gear_upgrades_wanted=True)
        self.assertIsNotNone(choice2)
        self.assertEqual(choice2["title"], "Silver Forge")

        report_txt = mgr.write_quest_report().read_text(encoding="utf-8")
        self.assertIn("Puzzles Not Yet Solvable", report_txt)
        self.assertIn("Arcane Chess Maze", report_txt)

    def test_riddle_bank_replay_learning_no_repeat_failed_and_needs_review(self) -> None:
        sleeps: list[float] = []
        sent: list[str] = []

        async def fake_sleep(sec: float) -> None:
            sleeps.append(sec)

        async def transport(cmd: str) -> list[str]:
            sent.append(cmd)
            if cmd == "say shadow":
                return ["The sphinx nods in approval! Correct! The stone door opens."]
            if cmd == "say map":
                return ["You have solved the riddle! Well answered!"]
            return ["Wrong answer. Nothing happens."]

        gate = CommandGate(self.db, transport)
        solver = RiddleSolver(self.db, gate, pacing_delay_sec=0.5, sleep_fn=fake_sleep)

        # 1. Seed a known riddle answer and verify replay increments success_count
        self.db.upsert_riddle(
            text="It follows you by light and vanishes in total dark.",
            normalized_text="it follows you by light and vanishes in total dark.",
            answer="shadow",
            source="Tower Gate",
            success_count_delta=1,
        )
        res_known = asyncio.run(
            solver.solve_riddle(
                "It follows you by light and vanishes in total dark.",
                source="Tower Gate",
            )
        )
        self.assertTrue(res_known["solved"])
        self.assertTrue(res_known["replayed"])
        self.assertEqual(res_known["success_count"], 2)
        self.assertEqual(sent, ["say shadow"])

        # 2. Unknown riddle where one of the <=3 noun candidates ("map") succeeds and is learned
        sent.clear()
        sleeps.clear()
        riddle_map = "I hold a city, a river, and a map without life. Who am I?"
        # Ensure 'map' is among noun candidates -> test solver solves within <= 3 guesses with pacing
        riddle_map_clear = "Read the map before a storm hits a cliff."
        res_learn = asyncio.run(solver.solve_riddle(riddle_map_clear, source="Align the Towers"))
        self.assertTrue(res_learn["solved"])
        self.assertEqual(res_learn["answer"], "map")
        stored = self.db.get_riddle(riddle_map_clear)
        self.assertEqual(stored["answer"], "map")
        self.assertEqual(stored["success_count"], 1)
        self.assertEqual(stored["needs_review"], 0)

        # 3. Unknown riddle that stays unsolved: tries at most 3 distinct noun candidates,
        # spaced by normal pacing, marks needs_review with full text, and NEVER repeats failed answers.
        sent.clear()
        sleeps.clear()
        unsolved_riddle = "Speak whether a candle, a mirror, or a goblet holds the ember."
        res_fail1 = asyncio.run(solver.solve_riddle(unsolved_riddle, source="Tower Puzzle"))
        self.assertFalse(res_fail1["solved"])
        self.assertTrue(res_fail1["needs_review"])
        self.assertEqual(len(res_fail1["attempts"]), 3)
        self.assertEqual(len(set(res_fail1["attempts"])), 3)
        # 3 attempts => 2 normal-pacing sleeps between attempts
        self.assertEqual(sleeps, [0.5, 0.5])

        row_unsolved = self.db.get_riddle(unsolved_riddle)
        self.assertIsNotNone(row_unsolved)
        self.assertEqual(row_unsolved["text"], unsolved_riddle)
        self.assertEqual(row_unsolved["needs_review"], 1)
        self.assertIsNone(row_unsolved["answer"])

        # Calling again (even with a fresh DB + RiddleSolver instance) MUST NOT repeat any failed answer!
        self.db.close()
        self.db = BotDatabase(self.db_path)
        gate2 = CommandGate(self.db, transport)
        solver2 = RiddleSolver(self.db, gate2, pacing_delay_sec=0.5, sleep_fn=fake_sleep)
        before_sends = len(sent)
        res_fail2 = asyncio.run(solver2.solve_riddle(unsolved_riddle, source="Tower Puzzle"))
        self.assertFalse(res_fail2["solved"])
        self.assertTrue(res_fail2["needs_review"])
        self.assertEqual(res_fail2["attempts"], [])
        self.assertEqual(len(sent), before_sends)

        # quest_report.txt includes riddles that need answers
        mgr = QuestCatalogManager(self.db, report_path=self.report_path)
        report_txt = mgr.write_quest_report().read_text(encoding="utf-8")
        self.assertIn("Riddles That Need Answers", report_txt)
        self.assertIn(unsolved_riddle, report_txt)


if __name__ == "__main__":
    unittest.main()
