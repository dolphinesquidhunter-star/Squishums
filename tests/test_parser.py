import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from dod_bot_pkg.db import BotDatabase
from dod_bot_pkg.parser import (
    StreamParser,
    parse_help_class_block,
    parse_hlist_block,
    parse_container_contents,
    parse_slist_block,
    parse_socials_headers,
    strip_ansi,
)


class TestDoDParser(unittest.TestCase):
    def test_ansi_strip(self) -> None:
        raw = "\x1b[1;31m[41/41hp 58/129m 220/220mv Room: <#1716> ] >\x1b[0m"
        self.assertEqual(strip_ansi(raw), "[41/41hp 58/129m 220/220mv Room: <#1716> ] >")

    def test_container_contents_parses_suffix_quantity_as_count(self) -> None:
        parsed = parse_container_contents([
            "a chest of armor contains:",
            "    a lantern",
            "    leather leggings (5)",
            "    a leather belt (5)",
            "    The Visor of Hilorex (5)",
            "    an iron bracer (4)",
        ])
        self.assertEqual(
            parsed["items"],
            [
                {"count": 1, "name": "a lantern"},
                {"count": 5, "name": "leather leggings"},
                {"count": 5, "name": "a leather belt"},
                {"count": 5, "name": "The Visor of Hilorex"},
                {"count": 4, "name": "an iron bracer"},
            ],
        )

    def test_normal_prompts_all_resource_types(self) -> None:
        parser = StreamParser()
        cases = [
            ("m", "mana"),
            ("Mana", "mana"),
            ("MANA", "mana"),
            ("bp", "bp"),
            ("Blood", "bp"),
            ("psi", "psi"),
            ("PSI", "psi"),
        ]
        for raw_res, expected_norm in cases:
            evts = parser.feed_line(f"[41/41hp 58/129{raw_res} 220/220mv Room: <#1716> ] >")
            self.assertEqual(len(evts), 1)
            self.assertEqual(evts[0].kind, "prompt_standard")
            self.assertEqual(evts[0].data["resource_type"], expected_norm)
            self.assertEqual(evts[0].data["room_vnum"], 1716)

        # Exact user prompt from live Dawn of Demise session
        evts_real = parser.feed_line("[26/26hp 120/120Mana 110/110mv Room: <#1730> ] >")
        self.assertEqual(len(evts_real), 1)
        self.assertEqual(evts_real[0].data["hp_cur"], 26)
        self.assertEqual(evts_real[0].data["hp_max"], 26)
        self.assertEqual(evts_real[0].data["resource_cur"], 120)
        self.assertEqual(evts_real[0].data["resource_max"], 120)
        self.assertEqual(evts_real[0].data["resource_type"], "mana")
        self.assertEqual(evts_real[0].data["mv_cur"], 110)
        self.assertEqual(evts_real[0].data["mv_max"], 110)
        self.assertEqual(evts_real[0].data["room_vnum"], 1730)

        # Bracketed starter prompts
        s1 = parser.feed_line("<20hp 278psi 100mv [night]>")[0]
        self.assertEqual(s1.data["resource_type"], "psi")
        self.assertEqual(s1.data["time_of_day"], "night")
        s2 = parser.feed_line("<31hp 95m 110mv [day]>")[0]
        self.assertEqual(s2.data["resource_type"], "mana")
        self.assertEqual(s2.data["time_of_day"], "day")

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
            "225 pages found.",
        ]
        lvl_range, entries, unknown = parse_hlist_block(lines)
        self.assertEqual(lvl_range, (0, 10))
        self.assertEqual(unknown, [])
        self.assertEqual(len(entries), 3)
        self.assertEqual(entries[0]["primary_keyword"], "CREATE WATER")
        self.assertEqual(entries[1]["aliases"], ["BACKSTAB", "BS", "KICK", "KILL", "MURDER"])

        sp = StreamParser()
        evts = []
        for l in lines:
            evts.extend(sp.feed_line(l))
        evts.extend(sp.flush_pending())
        hlist_entries = [e for e in evts if e.kind == "hlist_entry"]
        unknown_evts = [e for e in evts if e.kind == "unknown"]
        self.assertEqual(len(hlist_entries), 3)
        self.assertEqual(unknown_evts, [])

    def test_slist_block_with_wrapping(self) -> None:
        lines = [
            "Spell 1: armor (95%)    Spell 1: magic",
            "missile (88%)           Weapon 1: pugilism (50%)",
        ]
        entries, unknown = parse_slist_block("Mage", lines)
        self.assertEqual(unknown, [])
        self.assertEqual(len(entries), 3)
        self.assertEqual(entries[1]["name"], "magic missile")

    def test_help_class_and_socials_headers(self) -> None:
        classes = parse_help_class_block(["0 Mage   1 Cleric   2 Thief   10 Demon"])
        self.assertEqual(classes, [(0, "Mage"), (1, "Cleric"), (2, "Thief"), (10, "Demon")])

        socials, unk = parse_socials_headers(["accuse ack agree", "smile wave wink"])
        self.assertEqual(unk, [])
        self.assertEqual(socials, ["accuse", "ack", "agree", "smile", "wave", "wink"])

    def test_combat_lines_coin_vs_item_loot_and_unknown_fallback(self) -> None:
        parser = StreamParser()
        self.assertEqual(parser.feed_line("Your Apocalypse MUTILATES a big eel!")[0].kind, "combat_outgoing")
        self.assertEqual(parser.feed_line("Your absorb **** SMITES **** a big eel")[0].kind, "combat_outgoing")
        self.assertEqual(parser.feed_line("a big eel's tendril of lightning brushes you.")[0].kind, "combat_incoming")
        self.assertEqual(parser.feed_line("You dodge a big eel's attack.")[0].kind, "combat_avoidance")
        self.assertEqual(parser.feed_line("a big eel is DEAD!!")[0].kind, "combat_kill")
        self.assertEqual(parser.feed_line("You receive 143653 experience points.")[0].data["xp"], 143653)
        self.assertEqual(parser.feed_line("You get 70 copper pieces from the corpse of a big eel.")[0].kind, "combat_loot_coin")
        self.assertEqual(parser.feed_line("You get a steel dagger from the corpse of a big eel.")[0].kind, "combat_loot_item")
        self.assertEqual(parser.feed_line("Some totally undocumented MUD message.")[0].kind, "unknown")

    def test_db_room_reuse(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = BotDatabase(os.path.join(tmp, "test.db"))
            db.upsert_room(1716, "Temple Square", "Midgaard")
            conflicts = db.detect_vnum_reuse(1716, "Dark Reef", "Ocean")
            self.assertEqual(len(conflicts), 1)
            db.close()

    def test_full_score_and_level_up_parsing_persists_all_fields_and_trains(self) -> None:
        from dod_bot_pkg.brain import BotBrain
        from dod_bot_pkg.command_gate import CommandGate
        from dod_bot_pkg.config import BotConfig
        from dod_bot_pkg.supplies import SuppliesManager

        with tempfile.TemporaryDirectory() as tmp:
            db = BotDatabase(os.path.join(tmp, "score.db"))
            try:
                async def transport(cmd: str) -> list[str]:
                    return []

                gate = CommandGate(db, transport)
                sup = SuppliesManager(db, gate, auto_seed=False)
                score_lines = [
                    "Score for Kael, the Apprentice.",
                    "Name   : Kael                    Class : Warrior          Race : Half-Elf",
                    "Level  : 14                      Align : ignoble (-350)",
                    "Strength     : 18 (16)           Armor     : 42           Hitpoints : 210 of 230",
                    "Dexterity    : 15 (15)           Mana      : 115 of 140",
                    "Constitution : 17 (16)           Move      : 160 of 160",
                    "Intelligence : 13 (13)           Wisdom    : 12 (12)",
                    "Charisma     : 14 (14)           Luck      : 11 (11)",
                    "Total Copper : 2,450             Glory     : 9            Experience: 456,789",
                    "Practices    : 4                 Trains    : 2            Position  : Standing",
                ]
                parsed = sup.parse_score_stats(score_lines)
                self.assertEqual(parsed["char_name"], "Kael")
                self.assertEqual(parsed["class_name"], "Warrior")
                self.assertEqual(parsed["race"], "Half-Elf")
                self.assertEqual(parsed["level"], 14)
                self.assertEqual(parsed["alignment_label"], "ignoble")
                self.assertEqual(parsed["alignment"], -350)
                self.assertEqual(parsed["strength"], 18)
                self.assertEqual(parsed["dexterity"], 15)
                self.assertEqual(parsed["constitution"], 17)
                self.assertEqual(parsed["intelligence"], 13)
                self.assertEqual(parsed["wisdom"], 12)
                self.assertEqual(parsed["charisma"], 14)
                self.assertEqual(parsed["luck"], 11)
                self.assertEqual(parsed["armor"], 42)
                self.assertEqual(parsed["hp_cur"], 210)
                self.assertEqual(parsed["hp_max"], 230)
                self.assertEqual(parsed["resource_type"], "mana")
                self.assertEqual(parsed["resource_cur"], 115)
                self.assertEqual(parsed["resource_max"], 140)
                self.assertEqual(parsed["mv_cur"], 160)
                self.assertEqual(parsed["mv_max"], 160)
                self.assertEqual(parsed["xp_cur"], 456789)
                self.assertEqual(parsed["total_copper"], 2450)
                self.assertEqual(parsed["gold"], 24)
                self.assertEqual(parsed["glory"], 9)
                self.assertEqual(parsed["position"], "standing")
                self.assertEqual(parsed["train_points"], 2)
                self.assertEqual(parsed["practice_points"], 4)

                # Test level-up + gain stream lines through BotBrain
                cfg = BotConfig(db_path=os.path.join(tmp, "brain_lvl.db"))
                brain = BotBrain(cfg)
                try:
                    brain.db.update_character_vitals(level=14, train_points=2, practice_points=4)
                    brain.on_incoming_line("You raise a level!!", "You raise a level!!")
                    brain.on_incoming_line(
                        "Your gain is: 15/245 hp, 12/152 psi, 8/168 mv 3/7 prac 1/3 train.",
                        "Your gain is: 15/245 hp, 12/152 psi, 8/168 mv 3/7 prac 1/3 train.",
                    )
                    st = brain.db.get_character_state()
                    self.assertEqual(st["level"], 15)
                    self.assertEqual(st["hp_max"], 245)
                    self.assertEqual(st["resource_type"], "psi")
                    self.assertEqual(st["resource_max"], 152)
                    self.assertEqual(st["mv_max"], 168)
                    self.assertEqual(st["practice_points"], 7)
                    self.assertEqual(st["train_points"], 3)

                    # Incremental gain format ("You gain ... training session")
                    brain.on_incoming_line(
                        "You raise a level!! You gain 18 hp, 10 mana, 6 mv, 2 practices, and 1 train.",
                        "You raise a level!! You gain 18 hp, 10 mana, 6 mv, 2 practices, and 1 train.",
                    )
                    st2 = brain.db.get_character_state()
                    self.assertEqual(st2["level"], 16)
                    self.assertEqual(st2["train_points"], 4)
                    self.assertEqual(st2["practice_points"], 9)

                    # Variant phrasing: "training point" and "practice point"
                    brain.on_incoming_line(
                        "You gain 10 hp, 1 practice point, and 1 training point.",
                        "You gain 10 hp, 1 practice point, and 1 training point.",
                    )
                    st3 = brain.db.get_character_state()
                    self.assertEqual(st3["practice_points"], 10)
                    self.assertEqual(st3["train_points"], 5)
                finally:
                    brain.db.close()

                # Variant score formats (+alignment, 'You are ...', BP, Exp)
                v_parsed = sup.parse_score_stats([
                    "Name: Vex   Class: Vampire   Race: Undead",
                    "Level: 20   Align: you are devout (+850)",
                    "Hitpoints: 400/400   BP: 95/110   Move: 150/150   Exp: 900,000",
                ])
                self.assertEqual(v_parsed["alignment_label"], "devout")
                self.assertEqual(v_parsed["alignment"], 850)
                self.assertEqual(v_parsed["resource_type"], "bp")
                self.assertEqual(v_parsed["resource_cur"], 95)
                self.assertEqual(v_parsed["resource_max"], 110)
                self.assertEqual(v_parsed["xp_cur"], 900000)

                # Test reordered BOTF prompt tokens
                parser = StreamParser()
                ev = parser.feed_line(
                    "<BOTF|90/90hp 40/40m 0/0bp 80/80mv 250 120/500 day Opp:is bleeding Room:<#1730> Style:aggressive Flags:HS>",
                    is_prompt_hint=True,
                )[0]
                self.assertEqual(ev.data["opponent_condition"], "is bleeding")
                self.assertEqual(ev.data["room_vnum"], 1730)
                self.assertEqual(ev.data["combat_style"], "aggressive")
                self.assertEqual(ev.data["stealth_flags"], "HS")
            finally:
                db.close()


if __name__ == "__main__":
    unittest.main()
