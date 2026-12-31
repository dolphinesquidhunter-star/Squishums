"""Focused automated tests for autonomous Phase 1 research progression.

Uses pure unit checks plus an in-process localhost TCP mock Telnet server and isolated
temporary SQLite databases. These tests verify local implementation correctness and do
NOT constitute live tdod.org gameplay verification.
"""

from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from typing import Optional

from dod_bot_pkg.brain import BotBrain
from dod_bot_pkg.config import BotConfig
from dod_bot_pkg.db import BotDatabase
from dod_bot_pkg.dev_research import (
    DevTelnetResearchSession,
    ResearchTransportDisabledError,
)
from dod_bot_pkg.research_progression import (
    ProgressionObjective,
    ResearchProgressionController,
    build_saved_progress_report,
    classify_evidence_tier,
    compare_saved_characters,
    compute_adaptive_strategy_score,
    detect_help_contradiction,
    level_band_for,
    score_progression_candidates,
)
from dod_bot_pkg.telnet_client import GA, IAC, OPT_ECHO, OPT_SGA, WILL, WONT


class _ProgressionMockMudServer:
    """Stateful localhost TCP mock server modeling a minimal starter zone for automated testing."""

    def __init__(self, accounts: dict[str, dict]) -> None:
        self.accounts = {k.lower(): dict(v) for k, v in accounts.items()}
        self.server: Optional[asyncio.base_events.Server] = None
        self.port: int = 0
        self.commands_by_user: dict[str, list[str]] = {}
        self._writers: list[asyncio.StreamWriter] = []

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
    def _prompt(st: dict) -> bytes:
        s = f"\x1b[32m[{st['hp']}/{st['hp_max']}hp {st['mana']}/{st['mana_max']}mana {st['mv']}/{st['mv_max']}mv Room: <#{st['room']}>]>\x1b[0m"
        return s.encode("utf-8") + bytes((IAC, GA))

    @staticmethod
    async def _read_line(reader: asyncio.StreamReader) -> Optional[str]:
        buf = bytearray()
        while True:
            chunk = await reader.read(1024)
            if not chunk:
                return None
            i = 0
            while i < len(chunk):
                if chunk[i] == IAC and i + 2 < len(chunk):
                    i += 3
                    continue
                b = chunk[i]
                i += 1
                if b == 13:
                    continue
                if b == 10:
                    return buf.decode("utf-8", errors="replace")
                buf.append(b)

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self._writers.append(writer)
        try:
            writer.write(bytes((IAC, WILL, OPT_SGA)) + b"Welcome to Mock DoD!\r\nEnter your character's name or type NEW: " + bytes((IAC, GA)))
            await writer.drain()
            name = (await self._read_line(reader) or "").strip().lower()
            writer.write(bytes((IAC, WILL, OPT_ECHO)) + b"Password: " + bytes((IAC, GA)))
            await writer.drain()
            pw = await self._read_line(reader) or ""
            writer.write(bytes((IAC, WONT, OPT_ECHO)) + b"\r\n")
            acct = self.accounts.get(name)
            if not acct or pw != acct["password"]:
                writer.write(b"Wrong password.\r\n")
                await writer.drain()
                return
            st = acct
            self.commands_by_user.setdefault(name, [])
            writer.write(b"Press [ENTER]" + bytes((IAC, GA)))
            await writer.drain()
            _ = await self._read_line(reader)
            writer.write(b"Fading from reality into the Dawn of Demise...\r\n" + self._prompt(st))
            await writer.drain()

            while True:
                raw_cmd = await self._read_line(reader)
                if raw_cmd is None:
                    break
                cmd = raw_cmd.strip()
                clow = cmd.lower()
                self.commands_by_user[name].append(cmd)
                if clow == "quit":
                    writer.write(b"Alas, all good things must come to an end.\r\n")
                    await writer.drain()
                    break
                if clow == "score":
                    writer.write(
                        f"Name: {st['display_name']}  Race: {st['race']}  Class: {st['class_name']}  Level: {st['level']}\r\n"
                        f"Trains: {st['trains']}  Practices: {st['pracs']}\r\n"
                        f"Flavor note: carved marble hourglass hums softly.\r\n".encode("utf-8")
                    )
                elif clow == "affects":
                    writer.write(b"You are not affected by any spells.\r\n")
                elif clow == "equipment":
                    lines = [f"<{slot}> {item}" for slot, item in st["equipment"]]
                    writer.write(("\r\n".join(lines) + "\r\n").encode("utf-8"))
                elif clow == "inventory":
                    if not st["inventory"]:
                        writer.write(b"You are carrying:\r\n  Nothing.\r\n")
                    else:
                        writer.write(("You are carrying:\r\n" + "\r\n".join(f"  {i}" for i in st["inventory"]) + "\r\n").encode("utf-8"))
                elif clow == "practice":
                    entries = "  ".join(f"{k} {v}%" for k, v in st["skills"].items())
                    writer.write(f"{entries}\r\nYou have {st['pracs']} practice sessions left.\r\n".encode("utf-8"))
                elif clow.startswith("practice "):
                    sk = clow.split(" ", 1)[1].strip()
                    if st["pracs"] > 0 and sk in st["skills"]:
                        st["pracs"] -= 1
                        st["skills"][sk] = min(100, st["skills"][sk] + 15)
                        writer.write(f"You practice {sk}.\r\n".encode("utf-8"))
                    else:
                        writer.write(b"You can't do that.\r\n")
                elif clow == "train":
                    writer.write(f"You have {st['trains']} training sessions.\r\nYou can train: str int wis dex con.\r\n".encode("utf-8"))
                elif clow.startswith("train "):
                    if st["trains"] > 0:
                        st["trains"] -= 1
                        writer.write(b"Your constitution increases!\r\n")
                    else:
                        writer.write(b"You don't have enough trains.\r\n")
                elif clow == "quests":
                    if st["quests"]:
                        writer.write(("\r\n".join(st["quests"]) + "\r\n").encode("utf-8"))
                    else:
                        writer.write(b"You have no active quests.\r\n")
                elif clow == "quest request":
                    if st["room"] == 3003:
                        st["quests"].append("Slay the sewer rat in the Courtyard")
                        writer.write(b"The questmaster nods and assigns you a quest!\r\n")
                    else:
                        writer.write(b"You can't do that here.\r\n")
                elif clow == "where":
                    writer.write(b"You are in Academy of Myrlith.\r\n")
                elif clow == "exits":
                    ex_map = {3001: "north east", 3002: "south", 3003: "west"}
                    writer.write(f"[Exits: {ex_map[st['room']]}]\r\n".encode("utf-8"))
                elif clow == "look":
                    writer.write(self._describe_room(st))
                elif clow == "north" and st["room"] == 3001:
                    st["room"] = 3002
                    st["mv"] = max(0, st["mv"] - 2)
                    writer.write(self._describe_room(st))
                elif clow == "south" and st["room"] == 3002:
                    st["room"] = 3001
                    st["mv"] = max(0, st["mv"] - 2)
                    writer.write(self._describe_room(st))
                elif clow == "east" and st["room"] == 3001:
                    st["room"] = 3003
                    st["mv"] = max(0, st["mv"] - 2)
                    writer.write(self._describe_room(st))
                elif clow == "west" and st["room"] == 3003:
                    st["room"] = 3001
                    st["mv"] = max(0, st["mv"] - 2)
                    writer.write(self._describe_room(st))
                elif clow.startswith("consider "):
                    tgt = clow.split(" ", 1)[1].strip()
                    if st["room"] == 3002 and tgt == "rat" and st["rat_alive"]:
                        writer.write(b"The novice sewer rat looks like an easy match.\r\n")
                    else:
                        writer.write(b"They aren't here.\r\n")
                elif clow.startswith("kill "):
                    tgt = clow.split(" ", 1)[1].strip()
                    if st["room"] == 3002 and tgt == "rat" and st["rat_alive"]:
                        st["rat_alive"] = False
                        st["corpse_loot"] = ["an iron novice dagger"]
                        st["level"] += 1
                        st["hp_max"] += 15
                        st["hp"] = st["hp_max"]
                        writer.write(
                            b"Your blow strikes the novice sewer rat squarely!\r\n"
                            b"The novice sewer rat is DEAD!!\r\n"
                            b"You receive 250 experience points.\r\n"
                            + f"You have gained a level! Welcome to level {st['level']}!\r\n".encode("utf-8")
                        )
                    else:
                        writer.write(b"They aren't here.\r\n")
                elif clow == "get all corpse":
                    if st["corpse_loot"]:
                        looted = list(st["corpse_loot"])
                        st["corpse_loot"].clear()
                        st["inventory"].extend(looted)
                        for it in looted:
                            writer.write(f"You get {it} from the corpse.\r\n".encode("utf-8"))
                    else:
                        writer.write(b"You see no corpse here.\r\n")
                elif clow.startswith("wear "):
                    kw = clow.split(" ", 1)[1].strip()
                    match = next((i for i in st["inventory"] if kw in i.lower()), None)
                    if match:
                        st["inventory"].remove(match)
                        st["equipment"].append(("wielded", match))
                        writer.write(f"You wield {match}.\r\n".encode("utf-8"))
                    else:
                        writer.write(b"You see no such item.\r\n")
                elif clow == "firebolt":
                    # Actual cost is 25 mana (deliberately diverges from seeded 15 mana help entry)
                    st["mana"] = max(0, st["mana"] - 25)
                    writer.write(b"\x1b[1;31mA crackling bolt of crimson fire arcs toward the training dummy!\x1b[0m\r\n")
                elif clow == "bash":
                    st["mv"] = max(0, st["mv"] - 8)
                    writer.write(b"You slam your shoulder into the training dummy with a loud thud!\r\n")
                elif clow in ("rest", "stand"):
                    st["hp"] = st["hp_max"]
                    st["mana"] = st["mana_max"]
                    writer.write(f"You {clow}.\r\n".encode("utf-8"))
                else:
                    writer.write(b"Huh?\r\n")
                writer.write(self._prompt(st))
                await writer.drain()
        except Exception:
            pass

    @staticmethod
    def _describe_room(st: dict) -> bytes:
        if st["room"] == 3001:
            return (
                b"\x1b[1;33mTraining Hall\x1b[0m\r\n"
                b"A veteran guildmaster stands here ready to train recruits.\r\n"
                b"Strange scorch rings line the stone ceiling.\r\n"
                b"[Exits: north east]\r\n"
            )
        if st["room"] == 3002:
            mob_line = b"A novice sewer rat is standing here.\r\n" if st["rat_alive"] else b""
            return (
                b"\x1b[1;33mAcademy Courtyard\x1b[0m\r\n"
                b"Damp cobblestones glisten under lantern light.\r\n"
                + mob_line
                + b"[Exits: south]\r\n"
            )
        return (
            b"\x1b[1;33mQuestmaster's Alcove\x1b[0m\r\n"
            b"The royal questmaster stands here behind a stack of scrolls.\r\n"
            b"[Exits: west]\r\n"
        )


def _write_char_files(td: Path, char_id: str, char_name: str, password: str) -> tuple[Path, Path]:
    prof_path = td / f"profiles_{char_id}.json"
    cred_path = td / f"creds_{char_id}.json"
    prof_path.write_text(
        json.dumps(
            {
                "active_character": char_id,
                "credentials_file": str(cred_path),
                "trusted_players": [],
                "profiles": {
                    char_id: {
                        "name": char_name,
                        "preferred_prompt_style": "bot",
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    cred_path.write_text(
        json.dumps({"characters": {char_id: {"account_or_name": char_id, "password": password}}}),
        encoding="utf-8",
    )
    return prof_path, cred_path


class ResearchProgressionTests(unittest.TestCase):
    def test_research_strategy_stats_are_isolated_by_class_race(self) -> None:
        db = BotDatabase(":memory:")
        try:
            db.upsert_research_character("Remort", class_name="Warrior", race="Human", level=100)
            # Recreate the previous schema's key to exercise the in-place migration.
            db.conn.execute("DROP TABLE research_strategy_stats")
            db.conn.execute(
                """
                CREATE TABLE research_strategy_stats (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    char_key TEXT NOT NULL,
                    class_race_key TEXT NOT NULL DEFAULT '',
                    level_band TEXT NOT NULL DEFAULT '1-5',
                    strategy_key TEXT NOT NULL,
                    objective_kind TEXT NOT NULL,
                    attempts INTEGER NOT NULL DEFAULT 0,
                    successes INTEGER NOT NULL DEFAULT 0,
                    failures INTEGER NOT NULL DEFAULT 0,
                    deaths INTEGER NOT NULL DEFAULT 0,
                    total_xp_gained INTEGER NOT NULL DEFAULT 0,
                    total_duration_sec REAL NOT NULL DEFAULT 0.0,
                    avg_xp_per_min REAL NOT NULL DEFAULT 0.0,
                    success_rate REAL NOT NULL DEFAULT 0.0,
                    adaptive_score REAL NOT NULL DEFAULT 0.5,
                    last_outcome TEXT NOT NULL DEFAULT '',
                    last_lesson TEXT NOT NULL DEFAULT '',
                    cooldown_until_iso TEXT,
                    updated_at TEXT NOT NULL,
                    UNIQUE(char_key, level_band, strategy_key)
                )
                """
            )
            db.conn.execute(
                """INSERT INTO research_strategy_stats
                   (char_key, class_race_key, level_band, strategy_key, objective_kind,
                    attempts, successes, failures, deaths, total_xp_gained, total_duration_sec,
                    avg_xp_per_min, success_rate, adaptive_score, last_outcome, updated_at)
                   VALUES ('remort', 'Human / Warrior', '91-100', 'hunt:dragon', 'hunt',
                           5, 4, 1, 0, 5000, 300, 1000, 0.8, 0.9, 'succeeded', '2026-12-31')"""
            )
            db._migrate_research_strategy_class_scope()
            migrated = db.list_research_strategy_stats(
                char_key="remort", class_race_key="Human / Warrior", level_band="91-100"
            )
            self.assertEqual(len(migrated), 1)
            self.assertEqual(migrated[0]["attempts"], 5)
            warrior = db.upsert_research_strategy_stat(
                "Remort", class_race_key="Human / Warrior", level_band="91-100",
                strategy_key="hunt:dragon", objective_kind="hunt",
                attempts=5, successes=4, failures=1, deaths=0,
                total_xp_gained=5000, total_duration_sec=300,
                avg_xp_per_min=1000, success_rate=0.8, adaptive_score=0.9,
                last_outcome="succeeded",
            )
            ranger = db.upsert_research_strategy_stat(
                "Remort", class_race_key="Human / Ranger", level_band="91-100",
                strategy_key="hunt:dragon", objective_kind="hunt",
                attempts=1, successes=0, failures=1, deaths=1,
                total_xp_gained=0, total_duration_sec=120,
                avg_xp_per_min=0, success_rate=0.0, adaptive_score=0.1,
                last_outcome="failed",
            )
            self.assertEqual(warrior["attempts"], 5)
            self.assertEqual(ranger["attempts"], 1)
            self.assertEqual(len(db.list_research_strategy_stats(
                char_key="remort", class_race_key="Human / Warrior", level_band="91-100"
            )), 1)
            self.assertEqual(len(db.list_research_strategy_stats(
                char_key="remort", class_race_key="Human / Ranger", level_band="91-100"
            )), 1)
            self.assertEqual(len(db.list_research_strategy_stats(
                char_key="remort", level_band="91-100"
            )), 2)
        finally:
            db.conn.close()

    def test_research_strategy_stats_are_isolated_by_class_race(self) -> None:
        db = BotDatabase(":memory:")
        try:
            db.upsert_research_character("Remort", class_name="Warrior", race="Human", level=100)
            warrior = db.upsert_research_strategy_stat(
                "Remort", class_race_key="Human / Warrior", level_band="91-100",
                strategy_key="hunt:dragon", objective_kind="hunt",
                attempts=5, successes=4, failures=1, deaths=0,
                total_xp_gained=5000, total_duration_sec=300,
                avg_xp_per_min=1000, success_rate=0.8, adaptive_score=0.9,
                last_outcome="succeeded",
            )
            ranger = db.upsert_research_strategy_stat(
                "Remort", class_race_key="Human / Ranger", level_band="91-100",
                strategy_key="hunt:dragon", objective_kind="hunt",
                attempts=1, successes=0, failures=1, deaths=1,
                total_xp_gained=0, total_duration_sec=120,
                avg_xp_per_min=0, success_rate=0.0, adaptive_score=0.1,
                last_outcome="failed",
            )
            self.assertEqual(warrior["attempts"], 5)
            self.assertEqual(ranger["attempts"], 1)
            self.assertEqual(
                len(db.list_research_strategy_stats(
                    char_key="remort", class_race_key="Human / Warrior", level_band="91-100"
                )),
                1,
            )
            self.assertEqual(
                len(db.list_research_strategy_stats(
                    char_key="remort", class_race_key="Human / Ranger", level_band="91-100"
                )),
                1,
            )
            self.assertEqual(
                len(db.list_research_strategy_stats(char_key="remort", level_band="91-100")),
                2,
            )
        finally:
            db.conn.close()

    def test_evidence_tier_and_provenance_guards(self) -> None:
        self.assertEqual(level_band_for(1), "1-5")
        self.assertEqual(level_band_for(6), "6-10")
        self.assertEqual(level_band_for(100), "96-100")

        # Guesses & single observations must never be promoted to verified_mechanic
        self.assertEqual(classify_evidence_tier(0, 0, 0)[0], "hypothesis")
        self.assertEqual(classify_evidence_tier(1, 0, 0, min_confirmations=3)[0], "single_observation")
        self.assertEqual(classify_evidence_tier(2, 0, 0, min_confirmations=3)[0], "repeated_observation")
        self.assertEqual(classify_evidence_tier(3, 0, 0, min_confirmations=3)[0], "verified_mechanic")
        self.assertEqual(classify_evidence_tier(2, 1, 0, min_confirmations=3)[0], "contradicted")
        self.assertEqual(classify_evidence_tier(0, 3, 0, min_confirmations=3)[0], "refuted")
        self.assertEqual(classify_evidence_tier(0, 0, 2, min_confirmations=3)[0], "inconclusive")

        # Help contradiction normalization
        self.assertIsNone(detect_help_contradiction("spell", "firebolt", "resource_cost", "25 mana", "25"))
        diff = detect_help_contradiction("spell", "firebolt", "resource_cost", "15 mana", "25")
        self.assertIsNotNone(diff)
        self.assertEqual(diff["observed_value"], "25")

        # Database refuses premature promotion and synthetic provenance
        with tempfile.TemporaryDirectory() as td:
            db = BotDatabase(str(Path(td) / "guard.db"))
            try:
                with self.assertRaises(ValueError):
                    db.upsert_research_hypothesis(
                        "hyp_bad",
                        entity_type="spell",
                        entity_name="firebolt",
                        field_name="resource_cost",
                        statement="guess",
                        evidence_tier="verified_mechanic",
                        supporting_count=1,
                        contradicting_count=0,
                        min_confirmations=3,
                        status="verified",
                    )
                with self.assertRaises(ValueError):
                    db.record_raw_research_observation(
                        "Ariela",
                        session_id=None,
                        category="inspection",
                        command="score",
                        raw_ansi="fake",
                        plain_text="fake",
                        provenance="simulated",
                    )
            finally:
                db.conn.close()

    def test_adaptive_strategy_scoring_and_objective_ranking(self) -> None:
        good = compute_adaptive_strategy_score(attempts=5, successes=5, failures=0, deaths=0, avg_xp_per_min=900.0)
        bad = compute_adaptive_strategy_score(attempts=5, successes=1, failures=4, deaths=2, avg_xp_per_min=50.0)
        self.assertGreater(good, bad)

        # Low vitals must take priority over hunting
        ranked_low = score_progression_candidates(
            {"level": 3, "hp_pct": 0.30, "resource_pct": 0.80, "current_area": "Academy", "in_combat": False},
            huntable_targets=[{"name": "a sewer rat", "keyword": "rat"}],
        )
        self.assertEqual(ranked_low[0].kind, "survival_recover")

        # Healthy character with upgrade prefers equipping upgrade
        ranked_up = score_progression_candidates(
            {"level": 3, "hp_pct": 1.0, "resource_pct": 1.0, "current_area": "Academy", "in_combat": False},
            upgrade_candidates=[{"name": "an iron dagger", "keyword": "dagger"}],
            huntable_targets=[{"name": "a sewer rat", "keyword": "rat"}],
        )
        self.assertEqual(ranked_up[0].kind, "equipment_upgrade")

    def test_autonomous_progression_loop_multi_character_isolation_and_phase2_lock(self) -> None:
        async def scenario() -> None:
            server = _ProgressionMockMudServer(
                {
                    "ariela": {
                        "password": "magePass!1",
                        "display_name": "Ariela",
                        "race": "Elf",
                        "class_name": "Mage",
                        "level": 1,
                        "hp": 100,
                        "hp_max": 100,
                        "mana": 120,
                        "mana_max": 120,
                        "mv": 100,
                        "mv_max": 100,
                        "room": 3001,
                        "trains": 1,
                        "pracs": 1,
                        "skills": {"firebolt": 40},
                        "equipment": [("worn about body", "a cotton apprentice robe")],
                        "inventory": [],
                        "quests": [],
                        "rat_alive": True,
                        "corpse_loot": [],
                    },
                    "borin": {
                        "password": "warPass!2",
                        "display_name": "Borin",
                        "race": "Dwarf",
                        "class_name": "Warrior",
                        "level": 1,
                        "hp": 140,
                        "hp_max": 140,
                        "mana": 40,
                        "mana_max": 40,
                        "mv": 110,
                        "mv_max": 110,
                        "room": 3001,
                        "trains": 0,
                        "pracs": 0,
                        "skills": {"bash": 55},
                        "equipment": [("wielded", "a chipped bronze axe")],
                        "inventory": [],
                        "quests": [],
                        "rat_alive": True,
                        "corpse_loot": [],
                    },
                }
            )
            await server.start()
            try:
                with tempfile.TemporaryDirectory() as td_str:
                    td = Path(td_str)
                    db_path = str(td / "shared_research.db")
                    p1, c1 = _write_char_files(td, "ariela", "Ariela", "magePass!1")
                    brain1 = BotBrain(
                        BotConfig(
                            db_path=db_path,
                            profiles_path=str(p1),
                            credentials_path=str(c1),
                            mud_host="127.0.0.1",
                            mud_port=server.port,
                        )
                    )
                    # Seed a documented help claim that contradicts live firebolt cost (15 vs 25 mana)
                    brain1.world_intel.record_fact(
                        "spell",
                        "firebolt",
                        "resource_cost",
                        "15 mana",
                        source="help:FIREBOLT",
                        provenance="documented",
                        confidence=0.8,
                    )
                    sess1 = DevTelnetResearchSession(
                        brain1,
                        host="127.0.0.1",
                        port=server.port,
                        prompt_flush_delay_sec=0.02,
                        fallback_flush_delay_sec=0.08,
                        backoff_scale=0.02,
                    )
                    try:
                        auth1 = await sess1.connect_and_authenticate(login_timeout_sec=5.0)
                        self.assertTrue(auth1["authenticated"], auth1)
                        ctrl1 = ResearchProgressionController(brain1, sess1, target_level=100, default_min_confirmations=3)
                        init1 = await ctrl1.initialize_character()
                        self.assertTrue(init1["initialized"])
                        self.assertEqual(init1["profile"]["race"], "Elf")
                        self.assertEqual(init1["profile"]["class_name"], "Mage")
                        self.assertIn("firebolt", init1["profile"]["skills"])

                        # Step 1: Autonomous selection should train/practice with trainer present
                        s_train = await ctrl1.execute_cycle()
                        self.assertEqual(s_train["objective"]["kind"], "train_practice")
                        self.assertEqual(s_train["outcome"], "succeeded")
                        self.assertEqual(s_train["provenance"], "live_observation")

                        # Step 2: Explore north into Academy Courtyard (vnum 3002)
                        s_move = await ctrl1.execute_cycle(
                            objective=ProgressionObjective(
                                kind="explore_map",
                                target="north",
                                score=0.95,
                                rationale="test explore north",
                                strategy_key="explore_map:academy:north",
                            )
                        )
                        self.assertEqual(s_move["outcome"], "succeeded")
                        self.assertTrue(s_move["state_diff"]["room_changed"])

                        # Step 3: Autonomous loop hunts novice sewer rat -> gains 250 XP & reaches level 2 -> loots dagger
                        s_hunt = await ctrl1.execute_cycle()
                        self.assertEqual(s_hunt["objective"]["kind"], "hunt_xp")
                        self.assertEqual(s_hunt["outcome"], "succeeded")
                        self.assertEqual(s_hunt["level"], 2)
                        self.assertEqual(s_hunt["state_diff"]["xp_delta"], 250)

                        # Step 4: Autonomous selection equips looted iron novice dagger
                        s_eq = await ctrl1.execute_cycle()
                        self.assertEqual(s_eq["objective"]["kind"], "equipment_upgrade")
                        self.assertEqual(s_eq["outcome"], "succeeded")

                        # Step 5: Navigate back south -> east and accept a quest at questmaster
                        await ctrl1.execute_cycle(
                            objective=ProgressionObjective(
                                kind="explore_map", target="south", score=0.9, rationale="return", strategy_key="explore_map:south"
                            )
                        )
                        await ctrl1.execute_cycle(
                            objective=ProgressionObjective(
                                kind="explore_map", target="east", score=0.9, rationale="visit questmaster", strategy_key="explore_map:east"
                            )
                        )
                        s_quest = await ctrl1.execute_cycle(
                            objective=ProgressionObjective(
                                kind="quest", target="local_quest_giver", score=0.9, rationale="request quest", strategy_key="quest:local"
                            )
                        )
                        self.assertEqual(s_quest["outcome"], "succeeded")

                        # Step 6: Controlled ability trial catches help contradiction (15 vs 25 mana) without premature promotion
                        ab = await ctrl1.test_ability("firebolt", category="spell")
                        self.assertEqual(ab["resource_cost"], 25)
                        self.assertIsNotNone(ab["contradiction"])
                        hid = ab["contradiction"]["hypothesis"]["hypothesis_id"]
                        self.assertEqual(ab["contradiction"]["hypothesis"]["evidence_tier"], "single_observation")

                        # Two more confirming live trials promote to verified_mechanic (3/3)
                        for expected_tier in ("repeated_observation", "verified_mechanic"):
                            h_step = await ctrl1.execute_cycle(
                                objective=ProgressionObjective(
                                    kind="hypothesis_test",
                                    target=hid,
                                    score=0.95,
                                    rationale="confirm live firebolt mana cost",
                                    strategy_key=f"hypothesis_test:{hid}",
                                )
                            )
                            self.assertEqual(h_step["outcome"], "succeeded")
                            cur_h = brain1.db.get_research_hypothesis(hid)
                            self.assertEqual(cur_h["evidence_tier"], expected_tier)

                        # Verify #botstop stops progression loop immediately
                        brain1.engage_botstop("safety_test")
                        halted = await ctrl1.run_progression_loop(max_cycles=3)
                        self.assertEqual(halted["stop_reason"], "botstop_engaged")
                        self.assertEqual(halted["cycles_run"], 0)
                        brain1.kill_switch_active = False
                        brain1._user_botstop_tripped = False

                        # Raw ANSI observation containing flavor text was preserved verbatim
                        raw_obs = brain1.db.list_raw_research_observations(char_key="ariela", limit=100)
                        self.assertTrue(any("hourglass hums softly" in o["plain_text"] for o in raw_obs))
                    finally:
                        await sess1.close(reason="switch_char", send_quit=True)
                        brain1.db.conn.close()

                    # Second character (Borin, Dwarf Warrior) shares DB world knowledge with strict char isolation
                    p2, c2 = _write_char_files(td, "borin", "Borin", "warPass!2")
                    brain2 = BotBrain(
                        BotConfig(
                            db_path=db_path,
                            profiles_path=str(p2),
                            credentials_path=str(c2),
                            mud_host="127.0.0.1",
                            mud_port=server.port,
                        )
                    )
                    sess2 = DevTelnetResearchSession(
                        brain2,
                        host="127.0.0.1",
                        port=server.port,
                        prompt_flush_delay_sec=0.02,
                        fallback_flush_delay_sec=0.08,
                    )
                    try:
                        auth2 = await sess2.connect_and_authenticate(login_timeout_sec=5.0)
                        self.assertTrue(auth2["authenticated"], auth2)
                        ctrl2 = ResearchProgressionController(brain2, sess2, target_level=100)
                        init2 = await ctrl2.initialize_character()
                        self.assertEqual(init2["profile"]["level"], 1)
                        self.assertEqual(init2["profile"]["race"], "Dwarf")
                        self.assertEqual(init2["profile"]["class_name"], "Warrior")
                        self.assertIn("bash", init2["profile"]["skills"])
                        self.assertNotIn("firebolt", init2["profile"]["skills"])

                        # Run 1 autonomous cycle for Borin (navigates via shared map to slay rat)
                        loop2 = await ctrl2.run_progression_loop(max_cycles=1)
                        self.assertEqual(loop2["cycles_run"], 1)

                        # Ariela's saved progress stayed intact & isolated after restart
                        rep_ariela = build_saved_progress_report(brain2.db, "Ariela")
                        rep_borin = build_saved_progress_report(brain2.db, "Borin")
                        self.assertEqual(rep_ariela["character"]["level"], 2)
                        self.assertEqual(rep_ariela["character"]["class_name"], "Mage")
                        self.assertEqual(rep_ariela["character"]["race"], "Elf")
                        self.assertEqual(rep_borin["character"]["class_name"], "Warrior")
                        self.assertEqual(rep_borin["character"]["race"], "Dwarf")
                        self.assertIn("firebolt", rep_ariela["learned_abilities"])
                        self.assertNotIn("bash", rep_ariela["learned_abilities"])
                        self.assertIn("bash", rep_borin["learned_abilities"])
                        self.assertNotIn("firebolt", rep_borin["learned_abilities"])
                        self.assertGreaterEqual(rep_ariela["research_discoveries"]["verified_hypotheses_count"], 1)
                        self.assertEqual(rep_borin["research_discoveries"]["verified_hypotheses_count"], 0)
                        self.assertGreaterEqual(rep_borin["exploration_coverage"]["shared_known_rooms"], 3)

                        # Class/race comparison lists both groups cleanly
                        cmp = compare_saved_characters(brain2.db)
                        self.assertEqual(cmp["character_count"], 2)
                        combos = {g["class_race_key"] for g in cmp["by_class_race"]}
                        self.assertEqual(combos, {"Elf / Mage", "Dwarf / Warrior"})

                        # Phase 2 transition blocks further research progression while retaining all data
                        await sess2.transition_to_mudlet_gameplay(reason="ready_for_production_mudlet")
                        with self.assertRaises(ResearchTransportDisabledError):
                            await ctrl2.run_progression_loop(max_cycles=1)
                        retained = build_saved_progress_report(brain2.db, "Ariela")
                        self.assertTrue(retained["found"])
                        self.assertTrue(retained["mudlet_gameplay_locked"])
                        self.assertEqual(retained["character"]["total_xp_gained"], 250)
                    finally:
                        brain2.db.conn.close()
            finally:
                await server.stop()

        asyncio.run(scenario())


if __name__ == "__main__":
    unittest.main()
