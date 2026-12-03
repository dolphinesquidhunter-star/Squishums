import asyncio
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from crawler import MasterCrawler
from db import BotDatabase


class FakeMudServer:
    """Simulates SMAUG responses for crawler idempotency & resume tests."""

    def __init__(self, char_class: str = "Mage", char_level: int = 10, stop_after_cmds: int | None = None) -> None:
        self.char_class = char_class
        self.char_level = char_level
        self.stop_after_cmds = stop_after_cmds
        self.sent_commands: list[str] = []
        self.stopped = False
        self.crawler: MasterCrawler | None = None

    async def send(self, cmd: str) -> None:
        self.sent_commands.append(cmd)
        if self.stop_after_cmds is not None and len(self.sent_commands) >= self.stop_after_cmds:
            self.stopped = True
            if self.crawler:
                self.crawler.abort_capture()
            return

        lines = self._response_for(cmd)
        assert self.crawler is not None
        for line in lines:
            self.crawler.on_line(line, line, False)
        self.crawler.on_line(
            "[41/41hp 58/129m 220/220mv Room: <#1716> ] >",
            "[41/41hp 58/129m 220/220mv Room: <#1716> ] >",
            True,
        )

    def _response_for(self, cmd: str) -> list[str]:
        if cmd == "help class":
            return ["0 Mage   1 Cleric   2 Thief   10 Demon"]
        if cmd.startswith("slist "):
            target = cmd.split(" ", 1)[1]
            if target.lower() == self.char_class.lower():
                return [
                    "Spell 1: armor (95%)    Spell 2: magic",
                    "missile (88%)",
                ]
            return ["You cannot view spells for another class."]
        if cmd.startswith("hlist "):
            base = [
                f"Help Topics in level range 0 to {self.char_level}:",
                "  1 ARMOR 'MAGIC ARMOR'",
                "  5 BACKSTAB BS",
            ]
            if self.char_level >= 50:
                base.append(" 50 DEMONFIRE")
            return base
        if cmd.startswith("help "):
            kw = cmd[5:].strip("'")
            return [f"HELP BODY FOR {kw}", "Verified verbatim text."]
        if cmd == "areas":
            return ["{ 1 10} RoT   Midgaard"]
        if cmd == "deities":
            return ["Thoric"]
        if cmd == "quests":
            return ["Starter Quest"]
        if cmd == "clans":
            return ["Order of Dawn"]
        if cmd == "socials":
            return ["accuse ack agree smile"]
        return ["Unknown response"]


class TestMasterCrawler(unittest.IsolatedAsyncioTestCase):
    async def test_idempotent_rerun_and_resume_after_stop(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = os.path.join(tmp, "dod.db")
            db = BotDatabase(db_path)
            db.update_character_vitals(class_name="Mage", level=10)

            # Run 1: stop mid-crawl after 6 commands
            sim1 = FakeMudServer(char_class="Mage", char_level=10, stop_after_cmds=6)
            crawler1 = MasterCrawler(db, sim1.send, lambda: sim1.stopped)
            sim1.crawler = crawler1
            await crawler1.run_full_crawl()
            self.assertTrue(sim1.stopped)
            db.close()

            # Run 2: reopen DB and resume to completion
            db2 = BotDatabase(db_path)
            sim2 = FakeMudServer(char_class="Mage", char_level=10)
            crawler2 = MasterCrawler(db2, sim2.send, lambda: sim2.stopped)
            sim2.crawler = crawler2
            report2 = await crawler2.run_full_crawl()
            self.assertGreaterEqual(report2["help_topics_with_body"], 2)
            self.assertEqual(report2["skills"], 2)
            self.assertEqual(report2["socials_headers"], 4)

            # Run 3: re-run at same level -> no duplicate rows, minimal commands
            sim3 = FakeMudServer(char_class="Mage", char_level=10)
            crawler3 = MasterCrawler(db2, sim3.send, lambda: sim3.stopped)
            sim3.crawler = crawler3
            report3 = await crawler3.run_full_crawl()
            self.assertEqual(report3["help_topics"], report2["help_topics"])
            self.assertEqual(report3["skills"], report2["skills"])
            self.assertEqual(sim3.sent_commands, [])

            # Run 4: higher-level Demon logs in -> retries refused Demon slist + higher-level hlist
            db2.update_character_vitals(class_name="Demon", level=60)
            sim4 = FakeMudServer(char_class="Demon", char_level=60)
            crawler4 = MasterCrawler(db2, sim4.send, lambda: sim4.stopped)
            sim4.crawler = crawler4
            report4 = await crawler4.run_full_crawl()
            self.assertIn("slist Demon", sim4.sent_commands)
            self.assertIn("hlist 0 100", sim4.sent_commands)
            self.assertIn("help DEMONFIRE", sim4.sent_commands)
            self.assertGreater(report4["help_topics"], report3["help_topics"])
            db2.close()


if __name__ == "__main__":
    unittest.main()
