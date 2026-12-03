import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from config import BotConfig
from db import BotDatabase
from parser import (
    StreamParser,
    parse_help_class_block,
    parse_hlist_block,
    parse_slist_block,
    parse_socials_headers,
    strip_ansi,
)
from brain import SafetyGuard


class TestDoDParser(unittest.TestCase):
    def test_ansi_strip(self) -> None:
        raw = "\x1b[1;31m[41/41hp 58/129m 220/220mv Room: <#1716> ] >\x1b[0m"
        self.assertEqual(strip_ansi(raw), "[41/41hp 58/129m 220/220mv Room: <#1716> ] >")

    def test_normal_prompts_all_resource_types(self) -> None:
        parser = StreamParser()
        for res in ("m", "bp", "psi"):
            evts = parser.feed_line(f"[41/41hp 58/129{res} 220/220mv Room: <#1716> ] >")
            self.assertEqual(len(evts), 1)
            self.assertEqual(evts[0].kind, "prompt_standard")
            self.assertEqual(evts[0].data["resource_type"], res)
            self.assertEqual(evts[0].data["room_vnum"], 1716)

    def test_combat_prompt(self) -> None:
        parser = StreamParser()
        evts = parser.feed_line(
            "<4209/4209hp 110/110bp 1218mv 1470457881/29542119 -861 >[dusk]"
        )
        self.assertEqual(len(evts), 1)
        d = evts[0].data
        self.assertEqual(evts[0].kind, "prompt_combat")
        self.assertTrue(d["in_combat"])
        self.assertEqual(d["resource_type"], "bp")
        self.assertEqual(d["xp_cur"], 1470457881)
        self.assertEqual(d["xp_needed"], 29542119)
        self.assertEqual(d["alignment"], -861)
        self.assertEqual(d["time_of_day"], "dusk")

    def test_hlist_block_wrapping_and_quotes(self) -> None:
        lines = [
            "Help Topics in level range 0 to 10:",
            "  0 'CREATE WATER' WATER",
            "  1 BACKSTAB BS KICK",
            "    KILL MURDER",
            "  5 'ARMOR SPELL' ARMOR",
        ]
        lvl_range, entries, unknown = parse_hlist_block(lines)
        self.assertEqual(lvl_range, (0, 10))
        self.assertEqual(unknown, [])
        self.assertEqual(len(entries), 3)
        self.assertEqual(entries[0]["primary_keyword"], "CREATE WATER")
        self.assertEqual(entries[0]["aliases"], ["CREATE WATER", "WATER"])
        self.assertEqual(entries[1]["aliases"], ["BACKSTAB", "BS", "KICK", "KILL", "MURDER"])
        self.assertEqual(entries[2]["min_level"], 5)

    def test_slist_block_with_wrapping(self) -> None:
        lines = [
            "Spell 1: armor (95%)    Spell 1: magic",
            "missile (88%)           Weapon 1: pugilism (50%)",
        ]
        entries, unknown = parse_slist_block("Mage", lines)
        self.assertEqual(unknown, [])
        self.assertEqual(len(entries), 3)
        self.assertEqual(entries[0]["name"], "armor")
        self.assertEqual(entries[1]["name"], "magic missile")
        self.assertEqual(entries[2]["type"], "Weapon")
        self.assertEqual(entries[2]["adept_pct"], 50)

    def test_help_class_and_socials_headers(self) -> None:
        classes = parse_help_class_block(["0 Mage   1 Cleric   2 Thief   10 Demon"])
        self.assertEqual(classes, [(0, "Mage"), (1, "Cleric"), (2, "Thief"), (10, "Demon")])

        socials, unk = parse_socials_headers(["accuse ack agree", "smile wave wink"])
        self.assertEqual(unk, [])
        self.assertEqual(socials, ["accuse", "ack", "agree", "smile", "wave", "wink"])

    def test_combat_lines_and_unknown_fallback(self) -> None:
        parser = StreamParser()
        self.assertEqual(parser.feed_line("Your Apocalypse MUTILATES a big eel!")[0].kind, "combat_outgoing")
        self.assertEqual(parser.feed_line("Your absorb **** SMITES **** a big eel")[0].kind, "combat_outgoing")
        self.assertEqual(parser.feed_line("a big eel's tendril of lightning brushes you.")[0].kind, "combat_incoming")
        self.assertEqual(parser.feed_line("You dodge a big eel's attack.")[0].kind, "combat_avoidance")
        self.assertEqual(parser.feed_line("a big eel is DEAD!!")[0].kind, "combat_kill")
        self.assertEqual(parser.feed_line("You receive 143653 experience points.")[0].data["xp"], 143653)
        self.assertEqual(parser.feed_line("Some totally undocumented MUD message.")[0].kind, "unknown")

    def test_db_room_reuse_and_bp_guard(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = BotDatabase(os.path.join(tmp, "test.db"))
            db.upsert_room(1716, "Temple Square", "Midgaard")
            conflicts = db.detect_vnum_reuse(1716, "Dark Reef", "Ocean")
            self.assertEqual(len(conflicts), 1)
            db.close()

        guard = SafetyGuard(BotConfig())
        self.assertEqual(guard.evaluate_bp({"resource_type": "bp", "resource_cur": 110, "resource_max": 110}), "ok")
        self.assertEqual(guard.evaluate_bp({"resource_type": "bp", "resource_cur": 30, "resource_max": 110}), "refill_needed")
        self.assertEqual(guard.evaluate_bp({"resource_type": "bp", "resource_cur": 12, "resource_max": 110}), "critical_flee")


if __name__ == "__main__":
    unittest.main()
