"""Explicit player claims and immutable historical references are read-only at runtime."""
from __future__ import annotations
import tempfile
import unittest
from pathlib import Path
from dod_bot_pkg.db import BotDatabase
from dod_bot_pkg.knowledge import (
    KnowledgeManager, PLAYER_CLAIM_PARSER_VERSION,
    PHASE3B_PLAYER_CLAIM_SEEDS, EMPIRICAL_2026_12_05_SEEDS,
    CARTOBOT_KNOWLEDGE_SEEDS,
)

class TestPlayerClaimAndReferenceKnowledge(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = BotDatabase(Path(self.tmp.name) / "claims.db")
        self.km = KnowledgeManager(self.db)

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def test_explicit_claim_is_persisted_as_unverified_with_provenance(self) -> None:
        result = self.km.submit_player_claim(
            "Word of Recall works while resting.", player_name="player",
            subject="Word of Recall", domain="spell", predicate="position_requirement",
            effects={"minimum_position": "resting"},
        )
        claim = self.km.get_claim(result["id"], include_evidence=True)
        self.assertIsNotNone(claim)
        self.assertEqual(claim["source_type"], "player")
        self.assertEqual(claim["source_table"], "player_input")
        self.assertEqual(claim["parser_version"], PLAYER_CLAIM_PARSER_VERSION)
        self.assertIn(claim["verification_status"], ("unverified", "ambiguous"))
        self.assertLessEqual(claim["confidence"], 0.30)
        self.assertEqual(claim["evidence"][0]["speaker"], "player")
        self.assertFalse(hasattr(self.km, "seed_player_claims"))

    def test_all_three_immutable_reference_catalogues_are_preserved(self) -> None:
        self.assertEqual(len(PHASE3B_PLAYER_CLAIM_SEEDS), 26)
        self.assertEqual(len(EMPIRICAL_2026_12_05_SEEDS), 9)
        self.assertEqual(len(CARTOBOT_KNOWLEDGE_SEEDS), 19)
        rows = self.km.get_embedded_reference_claims()
        self.assertEqual(len(rows), 54)
        self.assertEqual(len({r["metadata"]["seed_key"] for r in rows}), 54)

    def test_embedded_references_are_queryable_without_database_writes(self) -> None:
        before = self.db.conn.execute("SELECT COUNT(*) FROM knowledge_claims").fetchone()[0]
        theodore = self.km.get_embedded_reference_claims("Theodore Dobbins")
        self.assertTrue(theodore)
        self.assertTrue(any("wandering shopkeeper" in r["source_text"] for r in theodore))
        cartobot = self.km.get_claims_by_knowledge_origin("cartobot_tested")
        self.assertTrue(cartobot)
        guidance = self.km.get_effective_guidance("Theodore Dobbins")
        self.assertTrue(any(r.get("embedded_reference") for r in guidance["unestablished_leads"]))
        after = self.db.conn.execute("SELECT COUNT(*) FROM knowledge_claims").fetchone()[0]
        self.assertEqual(before, after)

if __name__ == "__main__":
    unittest.main()
