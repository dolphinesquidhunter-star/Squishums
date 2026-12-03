import asyncio
import tempfile
import unittest
from pathlib import Path

from dod_bot_pkg.command_gate import CommandGate
from dod_bot_pkg.crawler import MasterCrawler
from dod_bot_pkg.db import BotDatabase


class TestMasterCrawler(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = BotDatabase(Path(self.tmp.name) / "test.db")
        self.db.update_character_vitals(char_name="Aria", class_name="Mage", level=10)

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def test_resumable_and_idempotent_crawl_via_command_gate(self) -> None:
        sent: list[str] = []

        async def transport(cmd: str) -> list[str]:
            sent.append(cmd)
            if cmd == "help class":
                return ["0 Mage  1 Cleric  2 Thief  3 Warrior  4 Vampire"]
            if cmd == "slist Mage":
                return ["Spell 1: armor (95%) Skill 2: dagger (80%)"]
            if cmd.startswith("slist "):
                return ["You cannot view another class's skill list."]
            if cmd == "hlist 0 100":
                return [
                    "Help Topics in level range 0 to 10:",
                    "0 ARMOR",
                    "0 'MAGIC MISSILE' MM",
                ]
            if cmd == "help ARMOR":
                return ["ARMOR: Improves AC by 20."]
            if cmd == "help 'MAGIC MISSILE'":
                return ["MAGIC MISSILE: Fires bolts of force."]
            if cmd == "areas":
                return ["{ 1 10} Roysten Midgaard"]
            if cmd in ("deities", "quests", "clans"):
                return ["None listed"]
            if cmd == "socials":
                return ["accuse admire smile wave"]
            return [f"Help text for {cmd}"]

        gate = CommandGate(self.db, transport)
        crawler = MasterCrawler(self.db, gate, is_stopped=lambda: False)
        report1 = asyncio.run(crawler.run_full_crawl())
        self.assertGreaterEqual(report1["help_topics"], 2)
        self.assertGreaterEqual(report1["skills"], 2)
        self.assertEqual(report1["areas"], 1)
        self.assertGreaterEqual(report1["socials_headers"], 4)

        # Verify Warrior queued as refused_wrong_class
        row = self.db.conn.execute(
            "SELECT status FROM class_crawl_status WHERE class_name = 'Warrior'"
        ).fetchone()
        self.assertEqual(row["status"], "refused_wrong_class")

        # Re-run as same Mage lvl 10: idempotent, no duplicates, no repeated hlist/help ARMOR
        before_count = len(sent)
        report2 = asyncio.run(crawler.run_full_crawl())
        self.assertEqual(report1["help_topics"], report2["help_topics"])
        self.assertEqual(sent.count("hlist 0 100"), 1)
        self.assertEqual(sent.count("help ARMOR"), 1)
        self.assertGreaterEqual(len(sent), before_count)


if __name__ == "__main__":
    unittest.main()
