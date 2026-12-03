"""Tests for Phase 3A: Knowledge Extraction & Player-Supplied Knowledge Foundation."""

from __future__ import annotations

import asyncio
import sqlite3
import tempfile
import unittest
from pathlib import Path

from dod_bot_pkg.command_gate import CommandGate
from dod_bot_pkg.crawler import MasterCrawler
from dod_bot_pkg.db import BotDatabase
from dod_bot_pkg.knowledge import (
    HELP_EXTRACTOR_PARSER_VERSION,
    PLAYER_CLAIM_PARSER_VERSION,
    KnowledgeManager,
    extract_candidates_from_help_topic,
)
from dod_bot_pkg.learning import LearningEngine
from dod_bot_pkg.run_analyzer import PERMANENT_TABLES, RunAnalyzer


class FakeClock:
    def __init__(self, start: float = 1_700_000_000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, sec: float) -> None:
        self.now += sec


class TestPhase3AKnowledgeClaims(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "phase3a.db"
        self.clock = FakeClock()
        self.db = BotDatabase(self.db_path, wall_clock=self.clock)
        self.km = KnowledgeManager(self.db, clock=self.clock)

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def test_help_extraction_provenance_and_conservative_guarantees(self) -> None:
        self.db.upsert_help_topic(
            primary_keyword="RECALL",
            min_level=5,
            aliases=["RECALL", "'WORD OF RECALL'"],
            keywords_raw="RECALL",
            body_plain=(
                "RECALL\n"
                "Syntax: recall\n"
                "Cost: 10 mana\n"
                "Classes: Mage, Cleric, Thief, Warrior\n"
                "Transports you back to your recall room.\n"
                "Cannot be used in no-recall rooms, and may fail if cursed.\n"
                "Rumored to attract wandering spirits near altars.\n"
                "See also: WORD OF RECALL\n"
            ),
        )
        self.db.upsert_help_topic(
            primary_keyword="IMMORTAL_COMMAND",
            min_level=51,
            aliases=["IMMORTAL_COMMAND"],
            keywords_raw="IMMORTAL_COMMAND",
            body_plain="You aren't high enough level to view this help file.",
        )

        res = self.km.extract_from_all_help_topics()
        self.assertEqual(res["help_topics_total"], 2)
        self.assertEqual(res["help_topics_with_body"], 2)
        self.assertGreaterEqual(res["claims_created"], 4)
        self.assertGreaterEqual(res["ambiguous_claims"], 1)
        self.assertGreaterEqual(res["unparsed_segments_saved"], 2)

        claims = self.km.query_claims(source_topic="RECALL", include_evidence=True)
        self.assertTrue(claims)

        # Conservative check: NEVER promote help-extracted claims to verified/corroborated
        for c in claims:
            self.assertEqual(c["source_type"], "help")
            self.assertEqual(c["source_table"], "help_topics")
            self.assertEqual(c["source_topic"], "RECALL")
            self.assertEqual(c["parser_version"], HELP_EXTRACTOR_PARSER_VERSION)
            self.assertTrue(c["source_doc_hash"])
            self.assertTrue(c["source_text_hash"])
            self.assertIn(c["verification_status"], ("unverified", "ambiguous"))
            self.assertLessEqual(c["confidence"], 0.45)
            self.assertTrue(c["evidence"])
            self.assertEqual(c["evidence"][0]["relation"], "origin")

        # Conservative check: hlist min_level=5 must NOT be invented as spell cast min_level
        min_lvl_claims = [c for c in claims if c["predicate"] == "min_level"]
        self.assertEqual(min_lvl_claims, [])

        # Check structured cost claim
        cost_claims = [c for c in claims if c["predicate"] == "resource_cost"]
        self.assertEqual(len(cost_claims), 1)
        self.assertEqual(cost_claims[0]["costs"], {"mana": 10})
        self.assertEqual(cost_claims[0]["source_text"], "Cost: 10 mana")
        self.assertEqual(cost_claims[0]["verification_status"], "unverified")

        # Ambiguous line is flagged ambiguous AND retained in unparsed segments
        amb_claims = self.km.get_ambiguous_claims(source_topic="RECALL")
        self.assertTrue(amb_claims)
        self.assertTrue(all(c["verification_status"] == "ambiguous" for c in amb_claims))
        self.assertTrue(all(c["ambiguity_reason"] for c in amb_claims))

        unparsed_recall = self.km.get_unparsed_segments(source_topic="RECALL")
        self.assertTrue(
            any("Rumored to attract wandering spirits" in u["plain_text"] for u in unparsed_recall)
        )
        unparsed_imm = self.km.get_unparsed_segments(source_topic="IMMORTAL_COMMAND")
        self.assertEqual(len(unparsed_imm), 1)
        self.assertEqual(unparsed_imm[0]["reason"], "help_refusal_or_missing")

    def test_missing_numeric_cost_or_duration_never_fabricated(self) -> None:
        parsed = extract_candidates_from_help_topic(
            {
                "primary_keyword": "BLOODFEED",
                "min_level": 10,
                "body_plain": (
                    "BLOODFEED\n"
                    "Cost: high mana\n"
                    "Duration: varies by caster level\n"
                    "May heal the caster in darkness.\n"
                ),
            }
        )
        cost_claims = [c for c in parsed["claims"] if c["predicate"] == "resource_cost"]
        self.assertEqual(len(cost_claims), 1)
        self.assertNotIn("mana", cost_claims[0]["costs"])
        self.assertIn("mana_unknown_amount", cost_claims[0]["costs"])
        self.assertTrue(cost_claims[0]["is_ambiguous"])

        dur_claims = [c for c in parsed["claims"] if c["predicate"] == "duration"]
        self.assertEqual(len(dur_claims), 1)
        self.assertIsNone(dur_claims[0]["effects"]["duration_sec"])
        self.assertTrue(dur_claims[0]["is_ambiguous"])
        self.assertGreaterEqual(len(parsed["unparsed_segments"]), 2)

    def test_idempotent_reextraction_duplicates_and_updates_preserve_provenance(self) -> None:
        self.db.upsert_help_topic(
            primary_keyword="ARMOR",
            min_level=1,
            aliases=["ARMOR"],
            keywords_raw="ARMOR",
            body_plain="Level: 1\nCost: 5 mana\nImproves armor class by 20.",
        )
        first = self.km.extract_from_all_help_topics()
        self.clock.advance(60.0)
        second = self.km.extract_from_all_help_topics()

        self.assertEqual(first["claims_created"], 3)
        self.assertEqual(second["claims_created"], 0)
        self.assertEqual(second["claims_unchanged"], 3)

        claims_before = self.km.query_claims(source_topic="ARMOR", include_evidence=True)
        self.assertEqual(len(claims_before), 3)
        ev_count_before = sum(len(c["evidence"]) for c in claims_before)
        self.assertEqual(ev_count_before, 3)

        # Update help topic body -> creates revised claim while retaining prior version provenance
        self.clock.advance(120.0)
        self.db.upsert_help_topic(
            primary_keyword="ARMOR",
            min_level=1,
            aliases=["ARMOR"],
            keywords_raw="ARMOR",
            body_plain="Level: 1\nCost: 8 mana\nImproves armor class by 20.",
        )
        third = self.km.extract_from_all_help_topics()
        self.assertEqual(third["claims_created"], 1)  # Only Cost: 8 mana is new

        active_cost = self.km.query_claims(
            subject="armor", predicate="resource_cost", include_evidence=True
        )
        self.assertEqual(len(active_cost), 1)
        self.assertEqual(active_cost[0]["costs"], {"mana": 8})
        # Prior "Cost: 5 mana" provenance is preserved on the updated claim's evidence log
        update_ev = [e for e in active_cost[0]["evidence"] if e["relation"] == "update"]
        self.assertEqual(len(update_ev), 1)
        self.assertEqual(update_ev[0]["source_text"], "Cost: 5 mana")

        # Explicit update_claim also snapshots prior provenance cleanly
        p1 = self.km.submit_player_claim(
            "Sanctuary lasts 10 ticks",
            player_name="Aria",
            subject="sanctuary",
            domain="spell",
            predicate="duration",
            effects={"duration_text": "10 ticks"},
        )
        self.clock.advance(30.0)
        p1_upd = self.km.update_claim(
            p1["id"],
            source_text="Sanctuary lasts 12 ticks",
            effects={"duration_text": "12 ticks"},
            update_reason="player_clarified",
            speaker="Aria",
        )
        self.assertEqual(p1_upd["source_text"], "Sanctuary lasts 12 ticks")
        self.assertEqual(p1_upd["captured_at_utc"], p1["captured_at_utc"])
        self.assertGreater(p1_upd["updated_at_utc"], p1["captured_at_utc"])
        self.assertTrue(
            any(
                e["relation"] == "update" and e["source_text"] == "Sanctuary lasts 10 ticks"
                for e in p1_upd["evidence"]
            )
        )

    def test_player_claim_api_deduplication_and_theodore_tracking_intact(self) -> None:
        # Preserve existing Theodore Dobbins live tracking in knat_entities
        self.db.upsert_knat_entity(
            entity_key="theodore_dobbins",
            name="Theodore Dobbins",
            role="theodore_dobbins",
            room_key="3001::Market Square::Midgaard",
            room_vnum=3001,
            is_mobile=True,
            details={"last_area": "Midgaard"},
        )

        c1 = self.km.submit_player_claim(
            "Theodore Dobbins sometimes sells rare charms during festivals",
            player_name="Kaelen",
            subject="Theodore Dobbins",
            domain="world_entity",
            predicate="mechanic_assertion",
            conditions={"context": "festival"},
            restrictions={"availability": "occasional"},
        )
        self.assertEqual(c1["source_type"], "player")
        self.assertEqual(c1["parser_version"], PLAYER_CLAIM_PARSER_VERSION)
        self.assertEqual(c1["verification_status"], "ambiguous")  # due to "sometimes"
        self.assertEqual(c1["applicable_context"], "festival")

        # Duplicate statement from a second player merges into the same claim & keeps both speakers
        self.clock.advance(45.0)
        c2 = self.km.submit_player_claim(
            "Theodore Dobbins sometimes sells rare charms during festivals",
            player_name="Lyra",
            subject="Theodore Dobbins",
            domain="world_entity",
            predicate="mechanic_assertion",
            conditions={"context": "festival"},
            restrictions={"availability": "occasional"},
        )
        self.assertEqual(c1["id"], c2["id"])
        self.assertEqual(c2["action"], "duplicate")
        speakers = {e.get("speaker") for e in c2["evidence"]}
        self.assertEqual(speakers, {"Kaelen", "Lyra"})

        # Non-ambiguous player claim is strictly unverified until tested
        c3 = self.km.submit_player_claim(
            "Searing orb requires level 12 to cast",
            player_name="Kaelen",
            subject="searing orb",
            domain="spell",
            predicate="min_level",
            conditions={"class_name": "Cleric", "min_level": 12},
            prerequisites=["skill:searing orb"],
        )
        self.assertEqual(c3["verification_status"], "unverified")
        self.assertEqual(c3["applicable_class"], "cleric")
        self.assertEqual(c3["applicable_min_level"], 12)
        self.assertEqual(c3["prerequisites"], ["skill:searing orb"])

        # knat_entities tracking of Theodore Dobbins remains completely untouched
        knat_rows = self.db.get_knat_entities(role="theodore_dobbins")
        self.assertEqual(len(knat_rows), 1)
        self.assertEqual(knat_rows[0]["room_vnum"], 3001)
        self.assertEqual(knat_rows[0]["details"], {"last_area": "Midgaard"})

    def test_conflicting_claims_and_context_separation(self) -> None:
        self.db.upsert_help_topic(
            primary_keyword="RECALL",
            min_level=1,
            aliases=["RECALL"],
            keywords_raw="RECALL",
            body_plain="Cost: 10 mana\n",
        )
        self.km.extract_from_all_help_topics()

        # General player claim contradicting help cost -> conflict!
        p_conflict = self.km.submit_player_claim(
            "Recall costs 25 mana",
            player_name="Dorn",
            subject="recall",
            domain="spell",
            predicate="resource_cost",
        )
        self.assertTrue(p_conflict["has_conflict"])
        conflicts = self.km.get_conflicts(subject="recall")
        self.assertEqual(len(conflicts), 2)
        ids = {c["id"] for c in conflicts}
        for c in conflicts:
            self.assertTrue(c["has_conflict"])
            self.assertEqual(set(c["conflicts_with"]), ids - {c["id"]})

        # Class-conditioned claim does NOT falsely conflict with general cost claim
        p_scoped = self.km.submit_player_claim(
            "Recall costs 30 mana for Vampires",
            player_name="Vlad",
            subject="recall",
            domain="spell",
            predicate="resource_cost",
            conditions={"class_name": "Vampire"},
        )
        self.assertFalse(p_scoped["has_conflict"])

        # Opposing negation polarity on general assertion -> conflict!
        a1 = self.km.submit_player_claim(
            "Sanctuary works inside dark rooms",
            player_name="Aria",
            subject="sanctuary",
            domain="spell",
            predicate="mechanic_assertion",
        )
        a2 = self.km.submit_player_claim(
            "Sanctuary does not work inside dark rooms",
            player_name="Bram",
            subject="sanctuary",
            domain="spell",
            predicate="mechanic_assertion",
        )
        self.assertFalse(a1["has_conflict"])
        self.assertTrue(a2["has_conflict"])
        self.assertIn(a1["id"], a2["conflicts_with"])

    def test_corroboration_refutation_persistence_and_pruning(self) -> None:
        claim = self.km.submit_player_claim(
            "Cure light costs 10 mana",
            player_name="Aria",
            subject="cure light",
            domain="spell",
            predicate="resource_cost",
            costs={"mana": 10},
        )
        self.assertEqual(claim["verification_status"], "unverified")
        init_conf = claim["confidence"]

        self.clock.advance(10.0)
        corr = self.km.record_corroboration(
            claim["id"],
            source_text="Observed mana drop from 100 to 90 casting cure light",
            source_type="empirical",
            details={"mana_before": 100, "mana_after": 90},
        )
        self.assertEqual(corr["verification_status"], "corroborated")
        self.assertEqual(corr["corroboration_count"], 1)
        self.assertEqual(corr["refutation_count"], 0)
        self.assertGreater(corr["confidence"], init_conf)

        self.clock.advance(10.0)
        mixed = self.km.record_refutation(
            claim["id"],
            source_text="Observed mana drop of 15 at level 2",
            source_type="experimental",
            conditions={"level": 2},
        )
        self.assertEqual(mixed["verification_status"], "partially_supported")
        self.assertEqual(mixed["corroboration_count"], 1)
        self.assertEqual(mixed["refutation_count"], 1)

        # Pure refutation path
        false_claim = self.km.submit_player_claim(
            "Flee never drops gold",
            player_name="Bram",
            subject="flee",
            domain="combat_mechanic",
            predicate="mechanic_assertion",
        )
        refuted = self.km.record_refutation(
            false_claim["id"],
            source_text="Lost 12 experience and witnessed mechanic mismatch",
            source_type="empirical",
        )
        self.assertEqual(refuted["verification_status"], "refuted")
        self.assertLess(refuted["confidence"], false_claim["confidence"])

        # Add transient raw logs + prune via RunAnalyzer -> knowledge tables MUST survive
        self.assertIn("knowledge_claims", PERMANENT_TABLES)
        self.assertIn("knowledge_claim_evidence", PERMANENT_TABLES)
        self.assertIn("knowledge_unparsed_segments", PERMANENT_TABLES)
        for i in range(10):
            self.db.log_raw_line(f"line {i}", f"line {i}", False, "general")
        ra = RunAnalyzer(self.db, retention_caps={"raw_logs": 2})
        ra.prune_transient_logs()
        raw_cnt = self.db.conn.execute("SELECT COUNT(*) AS c FROM raw_logs").fetchone()["c"]
        self.assertEqual(raw_cnt, 2)

        # Persistence across DB close + reopen
        self.db.close()
        reopened = BotDatabase(self.db_path, wall_clock=self.clock)
        try:
            km2 = KnowledgeManager(reopened, clock=self.clock)
            persisted = km2.get_claim(claim["id"], include_evidence=True)
            self.assertIsNotNone(persisted)
            assert persisted is not None
            self.assertEqual(persisted["verification_status"], "partially_supported")
            self.assertEqual(len(persisted["evidence"]), 3)
            self.assertEqual(km2.get_coverage_summary()["total_active_claims"], 2)
        finally:
            reopened.close()
            # Recreate self.db so tearDown closes cleanly
            self.db = BotDatabase(self.db_path, wall_clock=self.clock)

    def test_legacy_database_migration_compatibility(self) -> None:
        legacy_path = Path(self.tmp.name) / "legacy.db"
        conn = sqlite3.connect(legacy_path)
        conn.executescript(
            """
            CREATE TABLE character_state (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                char_name TEXT,
                class_name TEXT,
                level INTEGER,
                hp_cur INTEGER,
                hp_max INTEGER,
                resource_type TEXT DEFAULT 'mana',
                resource_cur INTEGER,
                resource_max INTEGER,
                mv_cur INTEGER,
                mv_max INTEGER,
                xp_cur INTEGER,
                xp_needed INTEGER,
                alignment INTEGER,
                room_vnum INTEGER,
                room_name TEXT,
                room_area TEXT,
                room_key TEXT,
                in_combat INTEGER NOT NULL DEFAULT 0,
                prompt_verified INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE help_topics (
                primary_keyword TEXT PRIMARY KEY,
                min_level INTEGER NOT NULL,
                aliases_json TEXT NOT NULL,
                keywords_raw TEXT NOT NULL,
                body_raw_ansi TEXT,
                body_plain TEXT,
                hlist_level_seen INTEGER,
                captured_at TEXT
            );
            INSERT INTO help_topics (
                primary_keyword, min_level, aliases_json, keywords_raw, body_plain, captured_at
            ) VALUES (
                'DEATH', 0, '["DEATH"]', 'DEATH',
                'Your corpse remains for 15 minutes before decaying.',
                '2025-01-01T00:00:00+00:00'
            );
            """
        )
        conn.commit()
        conn.close()

        migrated_db = BotDatabase(legacy_path, wall_clock=self.clock)
        try:
            km = KnowledgeManager(migrated_db, clock=self.clock)
            res = km.extract_from_all_help_topics()
            self.assertEqual(res["help_topics_with_body"], 1)
            self.assertEqual(res["claims_created"], 1)
            claims = km.query_claims(subject="death", include_evidence=True)
            self.assertEqual(len(claims), 1)
            self.assertEqual(claims[0]["effects"]["duration_sec"], 900.0)
            self.assertEqual(claims[0]["verification_status"], "unverified")
        finally:
            migrated_db.close()

    def test_crawler_and_learning_report_integration(self) -> None:
        self.db.update_character_vitals(char_name="Aria", class_name="Mage", level=10)

        async def transport(cmd: str) -> list[str]:
            if cmd == "help class":
                return ["0 Mage  1 Cleric  2 Thief  3 Warrior  4 Vampire"]
            if cmd == "slist Mage":
                return ["Spell 1: armor (95%)"]
            if cmd.startswith("slist "):
                return ["You cannot view another class's skill list."]
            if cmd == "hlist 0 100":
                return ["Help Topics in level range 0 to 10:", "0 ARMOR"]
            if cmd == "help ARMOR":
                return ["Level: 1", "Cost: 5 mana", "Improves AC by 20."]
            if cmd in ("areas", "deities", "quests", "clans"):
                return ["None listed"]
            if cmd == "socials":
                return ["smile wave"]
            return [f"Help text for {cmd}"]

        gate = CommandGate(self.db, transport)
        crawler = MasterCrawler(self.db, gate, is_stopped=lambda: False)
        asyncio.run(crawler.run_full_crawl())

        armor_claims = self.km.query_claims(subject="armor")
        self.assertTrue(any(c["predicate"] == "resource_cost" and c["costs"] == {"mana": 5} for c in armor_claims))

        counts = self.db.get_table_counts_report()
        self.assertGreaterEqual(counts["knowledge_claims"], 3)
        self.assertGreaterEqual(counts["knowledge_claim_evidence"], 3)

        le = LearningEngine(self.db)
        rep = le.build_knowledge_report_text()
        self.assertIn("=== Knowledge Claims & Provenance ===", rep)
        self.assertIn("Active Claims:", rep)


if __name__ == "__main__":
    unittest.main()
