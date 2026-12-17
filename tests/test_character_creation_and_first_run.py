"""Focused unit & localhost-TCP tests for autonomous research character
optimization, live-style creation, interrupted recovery, credential/profile
separation, `#botstop`/Phase-2 enforcement, and first-run research initialization.

Note: Localhost mock TCP tests verify local code behavior and prompt-machine
logic; live `tdod.org:4000` verification is executed separately against the
real Dawn of Demise server.
"""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from typing import Optional

from dod_bot_pkg.brain import BotBrain
from dod_bot_pkg.character_creation import (
    CLASS_LEGAL_RACES,
    ResearchCharacterCreator,
    evaluate_all_class_race_candidates,
    parse_ability_roll,
    should_keep_ability_roll,
)
from dod_bot_pkg.command_gate import FailedActionError
from dod_bot_pkg.config import (
    BotConfig,
    load_active_character_session,
    load_research_character_session,
    recover_character_credentials,
    save_research_profile_and_credentials,
)
from dod_bot_pkg.dev_research import (
    DevTelnetResearchSession,
    ResearchTransportDisabledError,
    check_dev_research_readiness,
    ensure_research_character_and_run,
    load_explicit_dev_research_session,
)
from dod_bot_pkg.telnet_client import DO, DONT, GA, IAC, OPT_ECHO, OPT_SGA, SB, SE, WILL, WONT

STARTER_PROMPT = b"\x1b[32m<24hp 100m 100mv (Day)>\x1b[0m" + bytes((IAC, GA))
BOT_PROMPT_1700 = b"\x1b[32m[BOT|24/24hp 100/100mana 0/0bp 100/100mv 0 0/1000 noon Room:#1700] >\x1b[0m" + bytes((IAC, GA))
BOT_PROMPT_1701 = b"\x1b[32m[BOT|24/24hp 100/100mana 0/0bp 99/100mv 0 0/1000 noon Room:#1701] >\x1b[0m" + bytes((IAC, GA))


class _MockDoDCreationAndResearchServer:
    """In-process TCP mock matching tdod.org:4000 creation prompts, stats, Hilorex, and starter world."""

    def __init__(
        self,
        *,
        taken_names: Optional[set[str]] = None,
        drop_after_password_confirm: bool = False,
        persist_pfile_on_drop: bool = True,
    ) -> None:
        self.taken_names = {x.lower() for x in (taken_names or set())}
        self.drop_after_password_confirm = drop_after_password_confirm
        self.persist_pfile_on_drop = persist_pfile_on_drop
        self.saved_accounts: dict[str, str] = {}
        self.server: Optional[asyncio.base_events.Server] = None
        self.port: int = 0
        self.connections: int = 0
        self.reroll_count: int = 0
        self.created_characters: list[dict[str, str]] = []
        self.commands_received: list[str] = []
        self._writers: list[asyncio.StreamWriter] = []
        self._dropped_once: bool = False
        self._bot_prompt_active: bool = False

    async def start(self) -> None:
        self.server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        self.port = int(self.server.sockets[0].getsockname()[1])

    async def stop(self) -> None:
        for w in list(self._writers):
            try:
                w.close()
                await w.wait_closed()
            except Exception:
                pass
        if self.server is not None:
            self.server.close()
            await self.server.wait_closed()

    @staticmethod
    def _strip_iac(data: bytes) -> bytes:
        out = bytearray()
        i = 0
        while i < len(data):
            if data[i] == IAC and i + 2 < len(data) and data[i + 1] in (WILL, WONT, DO, DONT):
                i += 3
                continue
            out.append(data[i])
            i += 1
        return bytes(out)

    async def _read_line(self, reader: asyncio.StreamReader) -> Optional[str]:
        buf = bytearray()
        while True:
            try:
                chunk = await reader.read(1024)
            except (ConnectionError, OSError):
                return None
            if not chunk:
                return None
            for b in self._strip_iac(chunk):
                if b == 13:
                    continue
                if b == 10:
                    return buf.decode("utf-8", errors="replace")
                buf.append(b)

    async def _send_stat_roll(self, writer: asyncio.StreamWriter, roll_idx: int) -> None:
        if roll_idx <= 3:
            # Weak/mediocre early rolls -> should trigger 3+ rerolls
            block = (
                "-=Ability Scores=-\r\n"
                "Strength     : 12    Constitution : 11    Wisdom       : 10\r\n"
                "Intelligence : 10    Dexterity    : 12    Charisma     : 11\r\n"
                "Luck         : 10\r\n"
                "-=Starting Money=-\r\n"
                "Copper       : 35    Silver       : 1     Electrum     : 0\r\n"
                "Hit <Enter> to reroll or <Y> to keep. "
            )
        else:
            # Strong 4th roll (102 total, high STR/CON/DEX/WIS) -> should be kept
            block = (
                "-=Ability Scores=-\r\n"
                "Strength     : 17    Constitution : 16    Wisdom       : 15\r\n"
                "Intelligence : 14    Dexterity    : 16    Charisma     : 12\r\n"
                "Luck         : 12\r\n"
                "-=Starting Money=-\r\n"
                "Copper       : 68    Silver       : 4     Electrum     : 1\r\n"
                "Hit <Enter> to reroll or <Y> to keep. "
            )
        writer.write(block.encode("utf-8"))
        await writer.drain()

    async def _enter_world_loop(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        *,
        char_name: str,
        chosen_class: str,
        chosen_race: str,
        is_new_char: bool,
    ) -> None:
        room = 1700
        if is_new_char:
            writer.write(
                b"The Avatar of Hilorex tells you 'Do you know how to play? Please say yes or no.'\r\n"
            )
        writer.write(BOT_PROMPT_1700 if self._bot_prompt_active else STARTER_PROMPT)
        await writer.drain()

        while True:
            raw_cmd = await self._read_line(reader)
            if raw_cmd is None:
                break
            cmd = raw_cmd.strip()
            self.commands_received.append(cmd)
            low = cmd.lower()

            if low == "quit":
                writer.write(b"Alas, all good things must come to an end.\r\n")
                await writer.drain()
                break
            elif low == "say no":
                writer.write(
                    b"The Avatar of Hilorex tells you 'Go northeast to find starter gear, and type HELP START.'\r\n"
                )
            elif low == "score":
                writer.write(
                    (
                        f"Score for {char_name}, level 1 {chosen_race} {chosen_class}.\r\n"
                        f"Race: {chosen_race}   Class: {chosen_class}   Level: 1\r\n"
                        "Strength: 17  Intelligence: 14  Wisdom: 15  Dexterity: 16  Constitution: 16  Charisma: 12  Luck: 12\r\n"
                        "Hitpoints: 24/24   Mana: 100/100   Move: 100/100\r\n"
                        "Alignment: Neutral (+0)   Experience: 0   Copper: 68   Silver: 4   Electrum: 1\r\n"
                        "Practice sessions: 5   Train sessions: 3\r\n"
                    ).encode("utf-8")
                )
            elif low in ("equipment", "eq"):
                writer.write(b"You are using:\r\n<used as light>     a flickering torch\r\n")
            elif low in ("inventory", "inv", "i"):
                writer.write(b"You are carrying:\r\n     a waterskin\r\n     a loaf of bread\r\n")
            elif low in ("practice", "prac"):
                writer.write(
                    b"[WEAPONS]\r\nswords                    15%  axes                      10%\r\n"
                    b"[SKILLS]\r\nsearch                     0%  second attack              0%\r\n"
                    b"[SPELLS]\r\ncure light                 0%\r\n"
                    b"You have 5 practice sessions left.\r\n"
                )
            elif low == "quests":
                writer.write(b"You have no active quests.\r\n")
            elif low == "affects":
                writer.write(b"You are not affected by any spells.\r\n")
            elif low == "where":
                writer.write(f"Players near you in Valley of Hilorex:\r\n{char_name:<15} A Magical Room\r\n".encode("utf-8"))
            elif low in ("look", "l"):
                if room == 1700:
                    writer.write(
                        b"A Magical Room\r\nSoft runes glow across obsidian flagstones.\r\n"
                        b"[Exits: north northeast]\r\n"
                    )
                else:
                    writer.write(
                        b"Altar of Hilorex\r\nThe Avatar of Hilorex stands before a crystal pool.\r\n"
                        b"The Avatar of Hilorex is standing here.\r\n"
                        b"A wooden chest sits here gathering dust.\r\n"
                        b"[Exits: southwest]\r\n"
                    )
            elif low == "exits":
                ex = "Exits:\r\nnorth - Hall of Training\r\nnortheast - Altar of Hilorex\r\n" if room == 1700 else "Exits:\r\nsouthwest - A Magical Room\r\n"
                writer.write(ex.encode("utf-8"))
            elif low in ("ne", "northeast") and room == 1700:
                room = 1701
                writer.write(
                    b"Altar of Hilorex\r\nThe Avatar of Hilorex stands before a crystal pool.\r\n"
                    b"The Avatar of Hilorex is standing here.\r\n"
                    b"[Exits: southwest]\r\n"
                )
            elif low in ("sw", "southwest") and room == 1701:
                room = 1700
                writer.write(
                    b"A Magical Room\r\nSoft runes glow across obsidian flagstones.\r\n"
                    b"[Exits: north northeast]\r\n"
                )
            elif low == "n" or low == "north":
                writer.write(b"A gentle magical barrier prevents going north yet.\r\n")
            elif low == "commands":
                writer.write(b"look score equipment inventory practice quests affects where exits hlist help\r\n")
            elif low == "hlist" or low.startswith("hlist "):
                writer.write(
                    b"Help Topics in level range 0 to 100:\r\n"
                    b"  0 RANGER\r\n"
                    b"  0 START\r\n"
                    b"  0 CONFIG\r\n"
                    b"  0 SEARCH\r\n"
                    b"There were 4 help topics found.\r\n"
                )
            elif low.startswith("help "):
                topic = low[5:].strip().strip("'")
                if topic == "config":
                    writer.write(b"Syntax: config +/-pager +/-prompt +/-autoexit +/-telnetga\r\n")
                elif topic == "start":
                    writer.write(b"Welcome! Bow to the Avatar of Hilorex and beware Yigos.\r\n")
                elif topic == "ranger":
                    writer.write(b"Ranger is the most adept class at surviving on its own.\r\n")
                elif topic == "search":
                    writer.write(b"Syntax: search [direction] - Reveals hidden doors.\r\n")
                else:
                    writer.write(f"Help entry for {topic.upper()}.\r\n".encode("utf-8"))
            elif low.startswith("config ") or low.startswith("prompt ") or low.startswith("fprompt "):
                if low == "prompt":
                    writer.write(b"Your prompt string is currently not set.\r\n")
                elif low == "fprompt":
                    writer.write(b"Your fighting prompt string is currently not set.\r\n")
                else:
                    if low.startswith("prompt [bot|"):
                        self._bot_prompt_active = True
                    writer.write(b"Ok.\r\n")
            elif low.startswith("consider ") or low == "con":
                writer.write(b"They aren't here.\r\n")
            elif low == "search":
                writer.write(b"You search the room carefully, finding nothing hidden.\r\n")
            else:
                writer.write(b"Ok.\r\n")

            if self._bot_prompt_active:
                writer.write(BOT_PROMPT_1701 if room == 1701 else BOT_PROMPT_1700)
            else:
                writer.write(STARTER_PROMPT)
            await writer.drain()

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.connections += 1
        self._writers.append(writer)
        try:
            writer.write(bytes((IAC, WILL, OPT_SGA, IAC, WILL, OPT_ECHO, IAC, DO, 24, IAC, SB, 24, 1, IAC, SE)))
            writer.write(b"Welcome to Dawn of Demise!\r\n")
            writer.write(b"Enter your character's name or type NEW: " + bytes((IAC, GA)))
            await writer.drain()

            first = await self._read_line(reader)
            if first is None:
                return
            first_clean = first.strip()

            # Existing account login path
            if first_clean.lower() != "new":
                acct = first_clean.lower()
                if acct in self.saved_accounts:
                    writer.write(bytes((IAC, WILL, OPT_ECHO)) + b"Password: " + bytes((IAC, GA)))
                    await writer.drain()
                    pw = await self._read_line(reader)
                    if pw is None:
                        return
                    writer.write(bytes((IAC, WONT, OPT_ECHO)) + b"\r\n")
                    if pw != self.saved_accounts[acct]:
                        writer.write(b"Wrong password.\r\n")
                        await writer.drain()
                        return
                    writer.write(b"Last connected from: 198.51.100.77\r\nPress [ENTER]" + bytes((IAC, GA)))
                    await writer.drain()
                    _ = await self._read_line(reader)
                    writer.write(b"Fading from reality into the Dawn of Demise...\r\n")
                    await self._enter_world_loop(
                        reader,
                        writer,
                        char_name=first_clean,
                        chosen_class="Ranger",
                        chosen_race="Half-Elf",
                        is_new_char=False,
                    )
                    return
                writer.write(b"No such player. Type NEW to create one.\r\nEnter your character's name or type NEW: ")
                await writer.drain()
                second = await self._read_line(reader)
                if second is None or second.strip().lower() != "new":
                    return

            # Creation workflow matching live tdod.org:4000 prompts
            writer.write(b"By what name dost thou wish to be known? ")
            await writer.drain()
            cand_name = await self._read_line(reader)
            if cand_name is None:
                return
            cand_name = cand_name.strip()
            if cand_name.lower() in self.taken_names:
                writer.write(b"That name is already taken. Please choose another.\r\n")
                await writer.drain()
                return

            writer.write(f"Did I get that right, {cand_name} (Y/N)? ".encode("utf-8"))
            await writer.drain()
            conf = await self._read_line(reader)
            if conf is None or not conf.strip().lower().startswith("y"):
                return

            writer.write(f"Pick a good password for {cand_name}: ".encode("utf-8"))
            await writer.drain()
            pw1 = await self._read_line(reader)
            if pw1 is None:
                return

            writer.write(b"Please retype the password to confirm: ")
            await writer.drain()
            pw2 = await self._read_line(reader)
            if pw2 is None or pw2 != pw1:
                return

            if self.drop_after_password_confirm and not self._dropped_once:
                self._dropped_once = True
                if self.persist_pfile_on_drop:
                    self.saved_accounts[cand_name.lower()] = pw1
                writer.close()
                return

            writer.write(b"What is your sex (M/F)? ")
            await writer.drain()
            _ = await self._read_line(reader)

            writer.write(b"-=CLASSES=-\r\nRanger  Druid  Cleric  Warrior\r\nPlease choose a class: ")
            await writer.drain()
            cls_choice = (await self._read_line(reader) or "").strip()

            writer.write(b"-=RACES=-\r\nHuman  Elf  Half-Elf  Gith  Drow  Sea-Elf\r\nType HELP [RACE] for more information.")
            await writer.drain()
            race_choice = (await self._read_line(reader) or "").strip()

            writer.write(b"-=STARTING ALIGNMENT=-\r\nGood  Neutral  Evil\r\nChoose your starting alignment: ")
            await writer.drain()
            _ = await self._read_line(reader)

            roll_idx = 1
            await self._send_stat_roll(writer, roll_idx)
            while True:
                resp = await self._read_line(reader)
                if resp is None:
                    return
                if resp.strip().lower().startswith("y"):
                    break
                self.reroll_count += 1
                roll_idx += 1
                await self._send_stat_roll(writer, roll_idx)

            writer.write(
                b"Would you like to make this character pkill?  You will be protected\r\n"
                b"until you reach level five, and then fair game.  If you are not sure,\r\n"
                b"select no.  You can always join a deadly clan later on.\r\n"
                b"Your choice(Y/N): "
            )
            await writer.drain()
            pkill_resp = (await self._read_line(reader) or "").strip()
            if pkill_resp.lower().startswith("y"):
                return

            writer.write(b"Would you like ANSI or no graphic/color support, (A/N)? ")
            await writer.drain()
            ansi_resp = (await self._read_line(reader) or "").strip()
            if not ansi_resp.lower().startswith("a"):
                return

            writer.write(b"Press [ENTER]" + bytes((IAC, GA)))
            await writer.drain()
            _ = await self._read_line(reader)
            writer.write(b"Fading from reality into the Dawn of Demise...\r\n")
            self.saved_accounts[cand_name.lower()] = pw1
            self.created_characters.append(
                {"name": cand_name, "class": cls_choice, "race": race_choice}
            )
            await self._enter_world_loop(
                reader,
                writer,
                char_name=cand_name,
                chosen_class=cls_choice,
                chosen_race=race_choice,
                is_new_char=True,
            )
        finally:
            try:
                writer.close()
            except Exception:
                pass


class TestCharacterCreationAndFirstRun(unittest.TestCase):
    def test_optimizer_evaluates_all_legal_pairs_with_reasoning(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "opt.db"
            brain = BotBrain(BotConfig(db_path=str(db_path), profiles_path=str(Path(tmp) / "p.json")))
            try:
                out = evaluate_all_class_race_candidates(brain.db)
            finally:
                brain.db.conn.close()

        expected_pairs = sum(len(v) for v in CLASS_LEGAL_RACES.values())
        self.assertEqual(out["total_legal_combinations"], expected_pairs)
        self.assertEqual(out["selected"]["class_name"], "Ranger")
        self.assertEqual(out["selected"]["race"], "Half-Elf")
        self.assertEqual(out["selected"]["alignment"], "Neutral")
        self.assertIn("most adept class at surviving on its own", out["optimization_reasoning"])
        # Ensure Vampires/Demons rank below safe hybrid healers due to fatal bp==0 constraint
        vamp_scores = [c["score"] for c in out["ranked_candidates"] if c["class_name"] == "Vampire"]
        self.assertTrue(all(out["selected"]["score"] > s for s in vamp_scores))

    def test_ability_roll_parser_and_bounded_reroll_policy(self) -> None:
        weak_lines = [
            "-=Ability Scores=-",
            "Strength     : 11    Constitution : 11    Wisdom       : 10",
            "Intelligence : 10    Dexterity    : 11    Charisma     : 12",
            "Luck         : 10",
            "-=Starting Money=-",
            "Copper       : 20    Silver       : 1     Electrum     : 0",
            "Hit <Enter> to reroll or <Y> to keep.",
        ]
        strong_lines = [
            "-=Ability Scores=-",
            "Strength     : 17    Constitution : 16    Wisdom       : 15",
            "Intelligence : 14    Dexterity    : 16    Charisma     : 12",
            "Luck         : 12",
            "-=Starting Money=-",
            "Copper       : 65    Silver       : 4     Electrum     : 1",
            "Hit <Enter> to reroll or <Y> to keep.",
        ]
        weak = parse_ability_roll(weak_lines)
        strong = parse_ability_roll(strong_lines)
        self.assertIsNotNone(weak)
        self.assertIsNotNone(strong)
        assert weak is not None and strong is not None
        self.assertEqual(weak["total_stats"], 75)
        self.assertEqual(strong["total_stats"], 102)
        keep_w, _ = should_keep_ability_roll(weak, class_name="Ranger", rerolls_done=1, max_rerolls=18)
        keep_s, _ = should_keep_ability_roll(strong, class_name="Ranger", rerolls_done=1, max_rerolls=18)
        keep_budget, _ = should_keep_ability_roll(weak, class_name="Ranger", rerolls_done=18, max_rerolls=18)
        self.assertFalse(keep_w)
        self.assertTrue(keep_s)
        self.assertTrue(keep_budget)

    def test_profile_preserves_loriska_and_no_silent_substitution(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p_path = Path(tmp) / "dod_profiles.json"
            c_path = Path(tmp) / "dod_local_credentials.json"
            db_path = Path(tmp) / "test.db"
            p_path.write_text(
                json.dumps(
                    {
                        "active_character": "loriska",
                        "credentials_file": "dod_local_credentials.json",
                        "trusted_players": [],
                        "profiles": {"loriska": {"name": "Loriska", "preferred_prompt_style": "bot"}},
                    },
                    indent=2,
                ),
                encoding="utf-8",
            )
            save_research_profile_and_credentials(
                p_path,
                c_path,
                profile_id="thaloren",
                char_name="Thaloren",
                race="Half-Elf",
                class_name="Ranger",
                password="SecretResearchPassword99",
                set_as_research_char=True,
                preserve_active_character=True,
            )

            # Password must NEVER appear in dod_profiles.json
            p_raw = p_path.read_text(encoding="utf-8")
            self.assertNotIn("SecretResearchPassword99", p_raw)
            p_json = json.loads(p_raw)
            self.assertEqual(p_json["active_character"], "loriska")
            self.assertEqual(p_json["research_character"], "thaloren")
            self.assertIn("loriska", p_json["profiles"])
            self.assertIn("thaloren", p_json["profiles"])

            # Loading active_character (Loriska) MUST NOT silently substitute Thaloren's password
            active_sess = load_active_character_session(p_path, c_path, env={})
            self.assertIsNotNone(active_sess)
            assert active_sess is not None
            self.assertEqual(active_sess.profile.name, "Loriska")
            self.assertIsNone(active_sess.credentials)

            brain = BotBrain(BotConfig(db_path=str(db_path), profiles_path=str(p_path), credentials_path=str(c_path)))
            try:
                rd = check_dev_research_readiness(brain, env={})
                self.assertFalse(rd["ready"])
                self.assertEqual(rd["character_name"], "Loriska")
                self.assertEqual(rd["reason"], "missing_credentials")
            finally:
                brain.db.conn.close()

            # Explicit research session resolves Thaloren + credentials
            res_sess = load_research_character_session(p_path, c_path, env={})
            self.assertIsNotNone(res_sess)
            assert res_sess is not None
            self.assertEqual(res_sess.profile.name, "Thaloren")
            self.assertIsNotNone(res_sess.credentials)

    def test_full_creation_stat_reroll_taken_name_hilorex_and_first_run_mock(self) -> None:
        async def _run() -> None:
            server = _MockDoDCreationAndResearchServer(taken_names={"Kaelindra"})
            await server.start()
            with tempfile.TemporaryDirectory() as tmp:
                p_path = Path(tmp) / "dod_profiles.json"
                c_path = Path(tmp) / "dod_local_credentials.json"
                db_path = Path(tmp) / "live_mock.db"
                p_path.write_text(
                    json.dumps(
                        {
                            "active_character": "loriska",
                            "credentials_file": "dod_local_credentials.json",
                            "trusted_players": [],
                            "profiles": {"loriska": {"name": "Loriska", "preferred_prompt_style": "bot"}},
                        },
                        indent=2,
                    ),
                    encoding="utf-8",
                )
                cfg = BotConfig(
                    db_path=str(db_path),
                    profiles_path=str(p_path),
                    credentials_path=str(c_path),
                    mud_host="127.0.0.1",
                    mud_port=server.port,
                    non_combat_min_delay=0.0,
                    non_combat_max_delay=0.0,
                )
                brain = BotBrain(cfg)
                try:
                    res = await ensure_research_character_and_run(
                        brain,
                        crawl_hlist=True,
                        max_hlist_fetches=10,
                        max_cycles=3,
                        max_duration_sec=15.0,
                        env={"DOD_MUD_HOST": "127.0.0.1", "DOD_MUD_PORT": str(server.port)},
                    )
                    self.assertTrue(res["started"])
                    self.assertTrue(res["created"])
                    self.assertTrue(res["authenticated"])
                    self.assertEqual(len(server.created_characters), 1)
                    created_name = server.created_characters[0]["name"]
                    self.assertEqual(created_name, "Thaloren")  # Kaelindra was rejected as taken
                    self.assertEqual(server.reroll_count, 3)  # 3 weak rolls skipped -> 4th strong kept
                    self.assertIn("say no", server.commands_received)

                    # Verify creation checkpoint & live-verified identity in DB
                    cre = brain.db.get_character_creation(created_name)
                    self.assertIsNotNone(cre)
                    assert cre is not None
                    self.assertEqual(cre["state"], "completed")
                    self.assertEqual(cre["chosen_class"], "Ranger")
                    self.assertEqual(cre["chosen_race"], "Half-Elf")
                    self.assertEqual(cre["rerolls_done"], 3)
                    self.assertEqual(cre["verified_score"]["class_name"], "Ranger")
                    self.assertEqual(cre["verified_score"]["race"], "Half-Elf")
                    self.assertEqual(cre["verified_score"]["level"], 1)
                    self.assertTrue(cre["verified_score"]["hilorex_say_no_done"])

                    # Verify Help HLIST archival & progression tables populated
                    self.assertGreaterEqual(int(res["hlist_completeness"]["acquired_count"]), 4)
                    self.assertGreaterEqual(len(brain.db.list_progression_steps("thaloren")), 1)
                    self.assertGreaterEqual(len(brain.db.list_raw_research_observations(char_key="thaloren")), 1)

                    # Verify secret never leaked into SQLite or dod_profiles.json
                    secret_pw = server.saved_accounts[created_name.lower()]
                    self.assertNotIn(secret_pw, p_path.read_text(encoding="utf-8"))
                    con = sqlite3.connect(str(db_path))
                    for tbl_row in con.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall():
                        tname = tbl_row[0]
                        for row in con.execute(f"SELECT * FROM {tname}").fetchall():
                            self.assertNotIn(secret_pw, str(row))
                    con.close()

                    # Verify Loriska preserved untouched
                    p_after = json.loads(p_path.read_text(encoding="utf-8"))
                    self.assertEqual(p_after["active_character"], "loriska")
                    self.assertEqual(p_after["research_character"], "thaloren")

                    # Re-running does NOT create a duplicate character
                    res2 = await ensure_research_character_and_run(
                        brain,
                        crawl_hlist=False,
                        max_cycles=1,
                        max_duration_sec=10.0,
                        env={"DOD_MUD_HOST": "127.0.0.1", "DOD_MUD_PORT": str(server.port)},
                    )
                    self.assertFalse(res2["created"])
                    self.assertTrue(res2["reused"])
                    self.assertEqual(len(server.created_characters), 1)
                finally:
                    brain.db.conn.close()
                    await server.stop()

        asyncio.run(_run())

    def test_interrupted_creation_recovers_without_duplicate(self) -> None:
        async def _run() -> None:
            server = _MockDoDCreationAndResearchServer(
                drop_after_password_confirm=True,
                persist_pfile_on_drop=True,
            )
            await server.start()
            with tempfile.TemporaryDirectory() as tmp:
                p_path = Path(tmp) / "dod_profiles.json"
                c_path = Path(tmp) / "dod_local_credentials.json"
                db_path = Path(tmp) / "recover.db"
                cfg = BotConfig(
                    db_path=str(db_path),
                    profiles_path=str(p_path),
                    credentials_path=str(c_path),
                    mud_host="127.0.0.1",
                    mud_port=server.port,
                    non_combat_min_delay=0.0,
                    non_combat_max_delay=0.0,
                )
                brain = BotBrain(cfg)
                try:
                    creator = ResearchCharacterCreator(
                        brain,
                        host="127.0.0.1",
                        port=server.port,
                        env={"DOD_MUD_HOST": "127.0.0.1", "DOD_MUD_PORT": str(server.port)},
                    )
                    with self.assertRaises(ConnectionError):
                        await creator.ensure_research_character()

                    interrupted = brain.db.get_character_creation("kaelindra")
                    self.assertIsNotNone(interrupted)
                    assert interrupted is not None
                    self.assertEqual(interrupted["state"], "interrupted")

                    # Second run resumes Kaelindra cleanly via saved credentials & password prompt
                    res = await creator.ensure_research_character()
                    self.assertTrue(res["created"])
                    self.assertEqual(res["verified_score"]["char_name"].lower(), "kaelindra")
                    self.assertEqual(len(brain.db.list_character_creations()), 1)
                finally:
                    brain.db.conn.close()
                    await server.stop()

        asyncio.run(_run())

    def test_botstop_and_phase2_mudlet_lock_block_creation(self) -> None:
        async def _run() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                cfg = BotConfig(
                    db_path=str(Path(tmp) / "guard.db"),
                    profiles_path=str(Path(tmp) / "p.json"),
                    credentials_path=str(Path(tmp) / "c.json"),
                )
                brain = BotBrain(cfg)
                try:
                    creator = ResearchCharacterCreator(brain, host="127.0.0.1", port=4000)
                    brain._user_botstop_tripped = True
                    brain.engage_botstop("test_stop")
                    with self.assertRaises(FailedActionError):
                        await creator.ensure_research_character()

                    brain._user_botstop_tripped = False
                    brain.kill_switch_active = False
                    await brain.activate_mudlet_gameplay_mode(reason="phase2_test")
                    with self.assertRaises(ResearchTransportDisabledError):
                        await creator.ensure_research_character()
                finally:
                    brain.db.conn.close()

        asyncio.run(_run())

    def test_run7_live_defect_regressions(self) -> None:
        from dod_bot_pkg.command_gate import CommandGate
        from dod_bot_pkg.dev_research import DevTelnetResearchSession
        from dod_bot_pkg.login import HILOREX_NEW_CHAR_RE
        from dod_bot_pkg.parser import parse_hlist_block
        from dod_bot_pkg.research_progression import (
            ResearchProgressionController,
            extract_room_and_event_signals,
        )

        # 1. HLIST double-quoted and unclosed single-quote keywords
        _rng, entries, _unk = parse_hlist_block(
            [
                "Help Topics in level range 0 to 100:",
                '    0 "GAMBLERS FORTUNE"',
                '    0 "REMOVE INVIS"',
                "    0 'GLORY RATES",
                "    1 'SPIRAL BLAST",
                "    0 AFFECTED 'AFFECTED BY'",
            ]
        )
        pks = [e["primary_keyword"] for e in entries]
        self.assertEqual(
            pks,
            ["GAMBLERS FORTUNE", "REMOVE INVIS", "GLORY RATES", "SPIRAL BLAST", "AFFECTED"],
        )
        self.assertEqual(entries[-1]["aliases"], ["AFFECTED", "AFFECTED BY"])

        # 2. Real DoD Hilorex new-char wording
        self.assertIsNotNone(
            HILOREX_NEW_CHAR_RE.search(
                'Hilorex, the arch magus tells you, "So, is this your first time playing on the Dawn?"'
            )
        )

        # 3. Failure registry and signal extraction classify What?, Invalid Command..., Config which option?
        self.assertEqual(CommandGate.match_failure_phrase(["Config which option?"]), "Config which option?")
        self.assertEqual(CommandGate.match_failure_phrase(["What?"]), "What?")
        sig_fail = extract_room_and_event_signals(["What?", "Invalid Command..."])
        self.assertEqual(len(sig_fail["failures"]), 2)

        async def _run() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                cfg = BotConfig(
                    db_path=str(Path(tmp) / "reg.db"),
                    profiles_path=str(Path(tmp) / "p.json"),
                    credentials_path=str(Path(tmp) / "c.json"),
                    mud_host="127.0.0.1",
                    mud_port=4000,
                )
                brain = BotBrain(cfg)
                try:
                    aff_res = brain.combat.parse_affects_output(["No cantrip or skill affects you."])
                    self.assertTrue(aff_res["no_affects"])
                    self.assertEqual(aff_res["unknown_count"], 0)
                    self.assertEqual(aff_res["buffs"], [])
                    # 4. Practice section headers classify weapons/tongues and exclude passives/styles
                    prac_lines = [
                        "[SPELLS]",
                        "[SKILLS]",
                        "cook                  0% standard style        0%",
                        "[WEAPONS]",
                        "axes                  0% bludgeons             0%",
                        "[TRAPS]",
                        "[TONGUES]",
                        "common              100% elvish              100%",
                        "You have 0 practice sessions left.",
                    ]
                    brain.db.update_character_vitals(char_name="Thaloren", class_name="Ranger", level=1)
                    brain.skills.parse_practice_output(prac_lines, char_name="Thaloren", class_name="Ranger", authoritative=True)
                    rows = {
                        r["skill_name"]: r["skill_type"]
                        for r in brain.db.conn.execute(
                            "SELECT skill_name, skill_type FROM character_skills WHERE char_name = 'Thaloren'"
                        ).fetchall()
                    }
                    self.assertEqual(rows["axes"], "Weapon")
                    self.assertEqual(rows["common"], "Tongue")
                    self.assertEqual(rows["cook"], "Skill")

                    sent_cmds: list[str] = []

                    async def _fake_send(cmd: str) -> list[str]:
                        sent_cmds.append(cmd)
                        if cmd == "equipment":
                            return ["You are using:", "Nothing.", ""]
                        if cmd == "inventory":
                            return ["You are carrying(0/6):", "     Nothing.", ""]
                        if cmd == "northeast":
                            return [
                                "Hilorex's Library",
                                "Books line every wall in towering oak shelves.",
                                "[Exits: none]",
                                'Hilorex, the arch magus tells you, "So, is this your first time playing on the Dawn?"',
                            ]
                        if cmd == "say no":
                            return ["Hilorex waves his hand and opens a path.", "[Exits: northeast]"]
                        if cmd == "look":
                            return ["Hilorex's Observatory", "A crystal dome.", "[Exits: northeast]"]
                        return ["Ok."]

                    from types import SimpleNamespace

                    fake_client = SimpleNamespace(is_connected=lambda: True)
                    sess = DevTelnetResearchSession(brain, host="127.0.0.1", port=4000)
                    sess.client = fake_client  # type: ignore[assignment]
                    brain.attach_dev_research_telnet(fake_client, research_session=sess)
                    brain.kill_switch_active = False
                    brain.gate._transport_send = _fake_send
                    brain.login.state = brain.login.state.LOGGED_IN

                    # 5. Startup equipment inspection succeeds without character_state.equipment_count
                    eq_inv = await brain._inspect_eq_inv_and_room()
                    self.assertTrue(eq_inv["equipment"])
                    self.assertTrue(eq_inv["inventory"])
                    self.assertEqual(brain.db.get_kv("equipped_slot_count"), 0)

                    # 6. ResearchProgressionController filters weapons/tongues/styles & tracks synthetic move + say no
                    ctrl = ResearchProgressionController(brain, sess)
                    ctrl._practice_skill_types = {"axes": "Weapon", "bludgeons": "Weapon", "common": "Tongue", "elvish": "Tongue", "cook": "Skill", "standard style": "Skill"}
                    brain.db.upsert_research_character(
                        "Thaloren",
                        class_name="Ranger",
                        race="Half-Elf",
                        skills={"axes": 0, "bludgeons": 0, "common": 100, "elvish": 100, "cook": 0, "standard style": 0},
                    )
                    brain.db.update_character_vitals(
                        room_vnum=1024793366,
                        room_title="An Unsettling Journey",
                        room_area="Hobgoblin Keep",
                        room_key="1024793366::An Unsettling Journey::Hobgoblin Keep",
                        prompt_has_vnum=0,
                    )
                    brain.db.upsert_room(1024793366, "An Unsettling Journey", "Hobgoblin Keep", exits_raw="[Exits: northeast]", is_synthetic_vnum=True)
                    ctrl._last_room_signals = {"exits": ["northeast"]}
                    ctrl._initialized = True
                    objs = ctrl.rank_objectives()
                    ab_targets = [o.target for o in objs if o.kind == "ability_experiment"]
                    self.assertEqual(ab_targets, ["cook"])

                    mv_obj = next(o for o in objs if o.kind == "explore_map")
                    cyc = await ctrl.execute_cycle(objective=mv_obj)
                    self.assertEqual(cyc["outcome"], "succeeded")
                    st_after = brain.db.get_character_state()
                    self.assertEqual(st_after["room_title"], "Hilorex's Observatory")
                    self.assertNotEqual(st_after["room_vnum"], 1024793366)
                    self.assertIn("say no", sent_cmds)
                    self.assertTrue(brain.login.hilorex_answered)
                finally:
                    brain.db.conn.close()

        asyncio.run(_run())

    def test_created_character_credentials_survive_restart_for_research_and_normal_login(self) -> None:
        async def _run() -> None:
            server = _MockDoDCreationAndResearchServer()
            await server.start()
            old_cwd = os.getcwd()
            with tempfile.TemporaryDirectory() as tmp:
                os.chdir(tmp)
                try:
                    sub = Path("configs")
                    sub.mkdir(parents=True, exist_ok=True)
                    p_rel = "configs/dod_profiles.json"
                    c_rel = "configs/dod_local_credentials.json"
                    db_rel = "configs/bot.db"
                    Path(p_rel).write_text(
                        json.dumps(
                            {
                                "active_character": "loriska",
                                "credentials_file": "dod_local_credentials.json",
                                "trusted_players": [],
                                "profiles": {"loriska": {"name": "Loriska", "preferred_prompt_style": "bot"}},
                            },
                            indent=2,
                        ),
                        encoding="utf-8",
                    )

                    cfg1 = BotConfig(
                        db_path=db_rel,
                        profiles_path=p_rel,
                        credentials_path=c_rel,
                        mud_host="127.0.0.1",
                        mud_port=server.port,
                        non_combat_min_delay=0.0,
                        non_combat_max_delay=0.0,
                    )
                    brain1 = BotBrain(cfg1)
                    try:
                        creator = ResearchCharacterCreator(
                            brain1,
                            host="127.0.0.1",
                            port=server.port,
                            env={},
                        )
                        cres = await creator.ensure_research_character(
                            preferred_name="Vaelorik",
                            close_after_verify=True,
                        )
                        self.assertTrue(cres["created"])
                        self.assertEqual(cres["verified_score"]["char_name"], "Vaelorik")
                    finally:
                        brain1.db.conn.close()

                    # Verify credentials file saved alongside profiles without directory doubling and strict 0o600 perms
                    self.assertTrue(Path(c_rel).exists())
                    self.assertFalse(Path("configs/configs/dod_local_credentials.json").exists())
                    self.assertEqual(Path(c_rel).stat().st_mode & 0o777, 0o600)

                    # Simulate full process restart with fresh BotConfig & BotBrain
                    cfg2 = BotConfig(
                        db_path=db_rel,
                        profiles_path=p_rel,
                        credentials_path=c_rel,
                        mud_host="127.0.0.1",
                        mud_port=server.port,
                        non_combat_min_delay=0.0,
                        non_combat_max_delay=0.0,
                    )
                    brain2 = BotBrain(cfg2)
                    try:
                        # Default active_character remains Loriska without leaking Vaelorik's secret
                        self.assertEqual(brain2.session.profile.name, "Loriska")
                        self.assertIsNone(brain2.session.credentials)

                        # Normal LoginManager loader for Vaelorik retrieves credentials
                        norm_sess = load_active_character_session(
                            p_rel, c_rel, character_id="vaelorik", env={}
                        )
                        self.assertIsNotNone(norm_sess)
                        assert norm_sess is not None
                        self.assertEqual(norm_sess.profile.name, "Vaelorik")
                        self.assertIsNotNone(norm_sess.credentials)

                        # Explicit research loader retrieves Vaelorik + credentials and authenticates live
                        res_sess = load_explicit_dev_research_session(
                            brain2, character_id="research", env={}
                        )
                        self.assertIsNotNone(res_sess)
                        assert res_sess is not None
                        self.assertEqual(res_sess.profile.name, "Vaelorik")
                        self.assertIsNotNone(res_sess.credentials)

                        rd = check_dev_research_readiness(brain2, env={})
                        self.assertTrue(rd["ready"])
                        self.assertEqual(rd["character_name"], "Vaelorik")

                        telnet_sess = DevTelnetResearchSession(brain2, auto_reconnect=False, login_timeout_sec=5.0)
                        auth = await telnet_sess.connect_and_authenticate()
                        self.assertTrue(auth["authenticated"])
                        await telnet_sess.close(reason="test_done", send_quit=False)
                    finally:
                        brain2.db.conn.close()
                finally:
                    os.chdir(old_cwd)
                    await server.stop()

        asyncio.run(_run())

    def test_missing_credentials_for_existing_research_char_preserves_profile_and_recovers(self) -> None:
        async def _run() -> None:
            server = _MockDoDCreationAndResearchServer()
            await server.start()
            server.saved_accounts["vaelorik"] = "ExistingMUDPass99"
            with tempfile.TemporaryDirectory() as tmp:
                p_path = Path(tmp) / "dod_profiles.json"
                c_path = Path(tmp) / "dod_local_credentials.json"
                db_path = Path(tmp) / "rec.db"
                p_path.write_text(
                    json.dumps(
                        {
                            "active_character": "loriska",
                            "credentials_file": "dod_local_credentials.json",
                            "trusted_players": [],
                            "profiles": {
                                "loriska": {"name": "Loriska", "preferred_prompt_style": "bot"},
                                "vaelorik": {
                                    "name": "Vaelorik",
                                    "preferred_prompt_style": "bot",
                                    "role": "dev_research",
                                    "race": "Half-elf",
                                    "class_name": "Ranger",
                                },
                            },
                            "research_character": "vaelorik",
                        },
                        indent=2,
                    ),
                    encoding="utf-8",
                )

                cfg = BotConfig(
                    db_path=str(db_path),
                    profiles_path=str(p_path),
                    credentials_path=str(c_path),
                    mud_host="127.0.0.1",
                    mud_port=server.port,
                    non_combat_min_delay=0.0,
                    non_combat_max_delay=0.0,
                )
                brain = BotBrain(cfg)
                try:
                    # Attempting create_and_research MUST NOT silently create another character or touch loriska
                    res = await ensure_research_character_and_run(
                        brain,
                        crawl_hlist=False,
                        max_cycles=1,
                        env={"DOD_MUD_HOST": "127.0.0.1", "DOD_MUD_PORT": str(server.port)},
                    )
                    self.assertFalse(res["started"])
                    self.assertFalse(res["created"])
                    self.assertTrue(res.get("recovery_required"))
                    self.assertEqual(server.created_characters, [])
                    p_check = json.loads(p_path.read_text(encoding="utf-8"))
                    self.assertEqual(p_check["active_character"], "loriska")
                    self.assertEqual(p_check["research_character"], "vaelorik")

                    # Explicit user-supplied recovery writes atomically (0o600) and redacts secret from result
                    rec_info = recover_character_credentials(
                        p_path,
                        c_path,
                        character_id="research",
                        password="ExistingMUDPass99",
                    )
                    self.assertTrue(rec_info["credentials_saved"])
                    self.assertEqual(rec_info["char_name"], "Vaelorik")
                    self.assertNotIn("ExistingMUDPass99", json.dumps(rec_info))
                    self.assertEqual(c_path.stat().st_mode & 0o777, 0o600)

                    # Restart & verify authentication succeeds with recovered credentials
                    brain2 = BotBrain(cfg)
                    try:
                        sess = load_explicit_dev_research_session(brain2, character_id="research", env={})
                        self.assertIsNotNone(sess)
                        assert sess is not None
                        self.assertEqual(sess.profile.name, "Vaelorik")
                        rd = check_dev_research_readiness(brain2, env={})
                        self.assertTrue(rd["ready"])

                        t_sess = DevTelnetResearchSession(brain2, auto_reconnect=False, login_timeout_sec=5.0)
                        auth = await t_sess.connect_and_authenticate()
                        self.assertTrue(auth["authenticated"])
                        await t_sess.close(reason="recovered_ok", send_quit=False)
                    finally:
                        brain2.db.conn.close()
                finally:
                    brain.db.conn.close()
                    await server.stop()

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main()
