"""Tests for Phase 3B: Seeding Player-Supplied Dawn of Demise Knowledge."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from dod_bot_pkg.db import BotDatabase
from dod_bot_pkg.knowledge import (
    PHASE3B_PLAYER_CLAIM_SEEDS,
    PLAYER_CLAIM_PARSER_VERSION,
    PLAYER_KNOWLEDGE_SEED_VERSION,
    KnowledgeManager,
    seed_player_knowledge,
)
from dod_bot_pkg.run_analyzer import RunAnalyzer


class FakeClock:
    def __init__(self, start: float = 1_700_100_000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, sec: float) -> None:
        self.now += sec


class TestPhase3BPlayerKnowledgeSeed(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "phase3b.db"
        self.clock = FakeClock()
        self.db = BotDatabase(self.db_path, wall_clock=self.clock)
        self.km = KnowledgeManager(self.db, clock=self.clock)

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def test_seed_all_player_claims_conservatively_with_provenance(self) -> None:
        res = self.km.seed_player_claims()
        self.assertEqual(res["seed_version"], PLAYER_KNOWLEDGE_SEED_VERSION)
        self.assertEqual(res["seed_count"], len(PHASE3B_PLAYER_CLAIM_SEEDS))
        self.assertEqual(res["claims_created"], len(PHASE3B_PLAYER_CLAIM_SEEDS))
        self.assertEqual(res["claims_duplicate"], 0)
        self.assertEqual(res["claims_unchanged"], 0)
        self.assertEqual(len(res["claim_ids"]), len(PHASE3B_PLAYER_CLAIM_SEEDS))

        all_claims = self.km.query_claims(include_evidence=True, limit=200)
        self.assertEqual(len(all_claims), len(PHASE3B_PLAYER_CLAIM_SEEDS))

        for claim in all_claims:
            self.assertEqual(claim["source_type"], "player")
            self.assertEqual(claim["source_table"], "player_input")
            self.assertEqual(claim["parser_version"], PLAYER_CLAIM_PARSER_VERSION)
            self.assertIn(claim["verification_status"], ("unverified", "ambiguous"))
            self.assertNotIn(claim["verification_status"], ("corroborated", "verified", "validated"))
            self.assertLessEqual(claim["confidence"], 0.30)
            self.assertFalse(claim["has_conflict"])
            self.assertEqual(len(claim["evidence"]), 1)
            self.assertEqual(claim["evidence"][0]["relation"], "origin")
            self.assertEqual(claim["evidence"][0]["speaker"], "player_brief")
            self.assertEqual(claim["evidence"][0]["source_text"], claim["source_text"])

        # Verify each of the 10 groups specifically
        by_key = res["by_seed_key"]

        # Group 1: Theodore Dobbins
        c1a = self.km.get_claim(by_key["1a_theodore_role_and_location"])
        c1b = self.km.get_claim(by_key["1b_theodore_estimated_level"])
        c1c = self.km.get_claim(by_key["1c_theodore_shopkeeper_safe_room"])
        assert c1a and c1b and c1c
        self.assertEqual(c1a["verification_status"], "unverified")
        self.assertEqual(c1a["effects"]["area"], "Knat")
        self.assertEqual(c1b["verification_status"], "ambiguous")
        self.assertTrue(c1b["is_ambiguous"])
        self.assertEqual(c1b["effects"]["estimated_level"], 100)
        self.assertIsNone(c1b["applicable_min_level"])
        self.assertEqual(c1c["verification_status"], "unverified")
        self.assertTrue(c1c["restrictions"]["must_wait_until_leaves_shop_room"])

        # Group 2: Death spell & Death scrolls vs Theodore
        c2a = self.km.get_claim(by_key["2a_death_spell_theodore_success_rate"])
        c2b = self.km.get_claim(by_key["2b_death_spell_consumes_blood"])
        c2c = self.km.get_claim(by_key["2c_scribed_death_scrolls_workaround"])
        c2d = self.km.get_claim(by_key["2d_death_spell_requires_repeated_trials"])
        assert c2a and c2b and c2c and c2d
        self.assertEqual(c2a["verification_status"], "ambiguous")
        self.assertEqual(c2a["effects"]["estimated_success_rate_pct_min"], 20)
        self.assertEqual(c2a["effects"]["estimated_success_rate_pct_max"], 25)
        self.assertEqual(c2b["verification_status"], "ambiguous")
        self.assertNotIn("bp", c2b["costs"])
        self.assertIn("bp_unknown_amount", c2b["costs"])
        self.assertEqual(c2c["verification_status"], "unverified")
        self.assertEqual(c2d["verification_status"], "unverified")
        self.assertTrue(c2d["restrictions"]["requires_repeated_trials_before_reliance"])

        # Group 3: Theodore corpse contents & nesting hazard
        c3a = self.km.get_claim(by_key["3a_theodore_corpse_contents"])
        c3b = self.km.get_claim(by_key["3b_theodore_corpse_nesting_hazard"])
        assert c3a and c3b
        self.assertEqual(c3a["verification_status"], "unverified")
        self.assertTrue(c3a["effects"]["includes_gold_spent"])
        self.assertEqual(c3b["verification_status"], "unverified")
        self.assertTrue(c3b["restrictions"]["other_mobs_can_pickup_and_nest_corpse"])

        # Group 4: NPC thieves
        c4a = self.km.get_claim(by_key["4a_npc_thief_steals_carried_gold_no_bags"])
        c4b = self.km.get_claim(by_key["4b_npc_thief_transfers_stolen_gold"])
        c4c = self.km.get_claim(by_key["4c_npc_thief_invisibility_and_uncertain_echo"])
        c4d = self.km.get_claim(by_key["4d_npc_thief_respawn_and_non_aggressive"])
        assert c4a and c4b and c4c and c4d
        self.assertTrue(c4a["restrictions"]["gold_cannot_be_stored_in_bags"])
        self.assertTrue(c4b["effects"]["thief_receives_gold"])
        self.assertEqual(c4c["verification_status"], "ambiguous")
        self.assertTrue(c4d["effects"]["non_aggressive_unless_attacked"])

        # Group 5: Player thief class
        c5a = self.km.get_claim(by_key["5a_player_thief_gold_stealing"])
        assert c5a
        self.assertEqual(c5a["applicable_class"], "thief")
        self.assertEqual(c5a["verification_status"], "unverified")

        # Group 6: Separate Dwarf Blacksmith above Blackmoor
        c6a = self.km.get_claim(by_key["6a_dwarf_blacksmith_location_distinct"])
        c6b = self.km.get_claim(by_key["6b_dwarf_blacksmith_estimated_level"])
        c6c = self.km.get_claim(by_key["6c_dwarf_blacksmith_repair_removed_eq"])
        c6d = self.km.get_claim(by_key["6d_dwarf_blacksmith_repair_gold_cost"])
        c6e = self.km.get_claim(by_key["6e_dwarf_blacksmith_uncertain_gold_recovery"])
        assert c6a and c6b and c6c and c6d and c6e
        self.assertEqual(c6a["restrictions"]["distinct_from"], "theodore dobbins")
        self.assertEqual(c6b["verification_status"], "ambiguous")
        self.assertEqual(c6c["effects"]["condition_command"], "eq")
        self.assertEqual(c6d["verification_status"], "ambiguous")
        self.assertIn("gold_unknown_amount", c6d["costs"])
        self.assertEqual(c6e["verification_status"], "ambiguous")
        self.assertTrue(c6e["is_ambiguous"])

        # Group 7: Charisma
        c7a = self.km.get_claim(by_key["7a_charisma_affects_merchant_costs"])
        assert c7a
        self.assertEqual(c7a["verification_status"], "ambiguous")
        self.assertFalse(c7a["effects"]["formula_known"])

        # Group 8: Potions & Scrolls
        c8a = self.km.get_claim(by_key["8a_potion_stomach_timer_consumption_limit"])
        c8b = self.km.get_claim(by_key["8b_scroll_exempt_from_potion_limit"])
        assert c8a and c8b
        self.assertEqual(c8a["verification_status"], "ambiguous")
        self.assertEqual(c8b["verification_status"], "unverified")

        # Group 9: Millennium item in Sands of Fire
        c9a = self.km.get_claim(by_key["9a_sands_of_fire_millennium_mage_item_lead"])
        assert c9a
        self.assertEqual(c9a["verification_status"], "ambiguous")
        self.assertEqual(c9a["applicable_class"], "mage")
        self.assertFalse(c9a["effects"]["item_identity_known"])

        # Group 10: Unidentified leads
        for k in (
            "10a_lead_endgame_mounts",
            "10b_lead_bag_burning_mobs",
            "10c_lead_high_resale_money_making_equipment",
        ):
            ck = self.km.get_claim(by_key[k])
            assert ck
            self.assertEqual(ck["verification_status"], "ambiguous")
            self.assertTrue(ck["effects"]["requires_identification"])

    def test_theodore_and_blacksmith_strictly_separated(self) -> None:
        self.db.upsert_knat_entity(
            entity_key="theodore_dobbins",
            name="Theodore Dobbins",
            role="theodore_dobbins",
            room_key="901::Knat Square::Knat",
            room_vnum=901,
            is_mobile=True,
        )
        self.km.seed_player_claims()

        theo_claims = self.km.query_claims(subject="Theodore Dobbins")
        smith_claims = self.km.query_claims(subject="dwarf blacksmith")

        self.assertEqual(len(theo_claims), 5)
        self.assertEqual(len(smith_claims), 5)
        theo_ids = {c["id"] for c in theo_claims}
        smith_ids = {c["id"] for c in smith_claims}
        self.assertEqual(theo_ids & smith_ids, set())

        for sc in smith_claims:
            self.assertNotIn("theodore", sc["subject"].lower())
            self.assertEqual(sc["applicable_context"], "dwarven village above blackmoor")

        knat_rows = self.db.get_knat_entities(role="theodore_dobbins")
        self.assertEqual(len(knat_rows), 1)
        self.assertEqual(knat_rows[0]["room_vnum"], 901)

    def test_idempotent_reruns_preserve_existing_evidence_and_no_duplicates(self) -> None:
        first = seed_player_knowledge(self.db, observed_at_utc=self.clock())
        self.clock.advance(60.0)

        # Record empirical corroboration & refutation before re-running seed
        c_loc_id = first["by_seed_key"]["1a_theodore_role_and_location"]
        c_rec_id = first["by_seed_key"]["6e_dwarf_blacksmith_uncertain_gold_recovery"]

        self.km.record_corroboration(
            c_loc_id,
            source_text="Saw Theodore Dobbins wandering in Knat market.",
            source_type="empirical",
        )
        self.km.record_refutation(
            c_rec_id,
            source_text="Observed recovery behavior did not match hypothesis in trial.",
            source_type="empirical",
        )
        self.clock.advance(60.0)

        # Second seed with same speaker: strictly unchanged, zero duplicates, evidence intact
        second = seed_player_knowledge(self.km, observed_at_utc=self.clock())
        self.assertEqual(second["claims_created"], 0)
        self.assertEqual(second["claims_duplicate"], 0)
        self.assertEqual(second["claims_unchanged"], len(PHASE3B_PLAYER_CLAIM_SEEDS))
        self.assertEqual(second["claim_ids"], first["claim_ids"])

        # Third seed with a second speaker: adds duplicate provenance without creating new rows or resetting status
        third = seed_player_knowledge(self.km, player_name="second_player", observed_at_utc=self.clock())
        self.assertEqual(third["claims_created"], 0)
        self.assertEqual(third["claims_duplicate"], len(PHASE3B_PLAYER_CLAIM_SEEDS))
        self.assertEqual(third["claim_ids"], first["claim_ids"])

        c_loc = self.km.get_claim(c_loc_id, include_evidence=True)
        c_rec = self.km.get_claim(c_rec_id, include_evidence=True)
        assert c_loc and c_rec
        self.assertEqual(c_loc["verification_status"], "corroborated")
        self.assertEqual(c_loc["corroboration_count"], 1)
        self.assertEqual(len(c_loc["evidence"]), 3)  # origin + empirical_corroboration + duplicate
        self.assertEqual(c_rec["verification_status"], "refuted")
        self.assertEqual(c_rec["refutation_count"], 1)
        self.assertEqual(len(c_rec["evidence"]), 3)

        # Total active claims count unchanged
        summary = self.km.get_coverage_summary()
        self.assertEqual(summary["total_active_claims"], len(PHASE3B_PLAYER_CLAIM_SEEDS))

        # Survives log pruning and DB restart
        ra = RunAnalyzer(self.db, retention_caps={"raw_logs": 1})
        self.db.log_raw_line("x", "x", False, "general")
        self.db.log_raw_line("y", "y", False, "general")
        ra.prune_transient_logs()

        self.db.close()
        reopened = BotDatabase(self.db_path, wall_clock=self.clock)
        try:
            km2 = KnowledgeManager(reopened, clock=self.clock)
            self.assertEqual(
                km2.get_coverage_summary()["total_active_claims"],
                len(PHASE3B_PLAYER_CLAIM_SEEDS),
            )
            persisted = km2.get_claim(c_loc_id, include_evidence=True)
            assert persisted is not None
            self.assertEqual(persisted["verification_status"], "corroborated")
            self.assertEqual(len(persisted["evidence"]), 3)
        finally:
            reopened.close()
            self.db = BotDatabase(self.db_path, wall_clock=self.clock)


if __name__ == "__main__":
    unittest.main()
