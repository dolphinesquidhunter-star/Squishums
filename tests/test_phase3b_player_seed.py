"""Player knowledge is submitted explicitly; runtime seed/import APIs are forbidden."""
from __future__ import annotations
import tempfile
import unittest
from pathlib import Path
from dod_bot_pkg.db import BotDatabase
from dod_bot_pkg.knowledge import KnowledgeManager, PLAYER_CLAIM_PARSER_VERSION

class TestExplicitPlayerClaims(unittest.TestCase):
    def test_explicit_claim_is_persisted_as_unverified_with_provenance(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db=BotDatabase(Path(tmp)/"claims.db")
            try:
                km=KnowledgeManager(db)
                result=km.submit_player_claim(
                    "Word of Recall works while resting.", player_name="player",
                    subject="Word of Recall", domain="spell", predicate="position_requirement",
                    effects={"minimum_position":"resting"},
                )
                claim=km.get_claim(result["id"], include_evidence=True)
                self.assertIsNotNone(claim)
                self.assertEqual(claim["source_type"],"player")
                self.assertEqual(claim["source_table"],"player_input")
                self.assertEqual(claim["parser_version"],PLAYER_CLAIM_PARSER_VERSION)
                self.assertIn(claim["verification_status"],("unverified","ambiguous"))
                self.assertLessEqual(claim["confidence"],0.30)
                self.assertEqual(claim["evidence"][0]["speaker"],"player")
                self.assertFalse(hasattr(km,"seed_player_claims"))
            finally:
                db.close()

if __name__ == "__main__":
    unittest.main()
