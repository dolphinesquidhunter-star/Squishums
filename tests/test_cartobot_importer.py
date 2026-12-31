"""Verification suite for Cartobot source-bundle extraction, import, provenance, and upgraded parsers."""

from __future__ import annotations

import asyncio
import hashlib
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from dod_bot_pkg.area_readiness import AreaReadinessManager
from dod_bot_pkg.bosses import BossEngine
from dod_bot_pkg.cartobot_importer import (
    CARTOBOT_IMPORTER_VERSION,
    compute_cartobot_effective_source_hash,
    EXCLUDED_SCAFFOLDING_FILES,
    extract_dodbot_ast_facts,
    get_cartobot_avoid_advisory_for_vnum,
    get_cartobot_import_summary,
    import_cartobot_bundle,
    query_imported_cartobot_knowledge,
    resolve_cartobot_bundle_path,
    split_bundle_sections,
    SOURCE3_MANIFEST_NAME,
    _verified_cartobot_3_sources,
    cartobot_3_source_status,
)
from dod_bot_pkg.catalogue import CatalogueManager, parse_shop_list_output
from dod_bot_pkg.command_gate import CommandGate
from dod_bot_pkg.db import BotDatabase
from dod_bot_pkg.equipment import EquipmentManager
from dod_bot_pkg.knowledge import (
    KnowledgeManager,
    seed_cartobot_knowledge,
    seed_empirical_log_knowledge,
)
from dod_bot_pkg.parser import HALLUC_RE, parse_favor_rank, parse_mental_state_line
from dod_bot_pkg.supplies import SuppliesManager
from dod_bot_pkg.survival import SurvivalPlanner


class FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = float(start)

    def __call__(self) -> float:
        return self.now


class TestCartobotSourceBundleImporter(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "test_bundle_import.db"
        self.clock = FakeClock()
        self.db = BotDatabase(self.db_path, wall_clock=self.clock)
        self.db.update_character_vitals(
            char_name="Kaelen",
            class_name="Warrior",
            race="Human",
            level=20,
            hp_cur=250,
            hp_max=250,
            resource_type="mana",
            resource_cur=100,
            resource_max=100,
            mv_cur=120,
            mv_max=120,
            alignment=100,
            gold=50,
            total_copper=5000,
            position="standing",
        )
        self.bundle_path = resolve_cartobot_bundle_path()

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def test_01_bundle_section_splitting_and_ast_extraction(self) -> None:
        self.assertTrue(self.bundle_path.exists(), f"Bundle missing at {self.bundle_path}")
        if self.bundle_path.name == SOURCE3_MANIFEST_NAME:
            verified = _verified_cartobot_3_sources()
            self.assertIsNotNone(verified, "Cartobot (3) manifest must verify")
            assert verified is not None
            sections = verified[2]
            self.assertEqual(set(sections), {"cartobot/dodbot.py", "cartobot/README.md"})
        else:
            raw = self.bundle_path.read_text(encoding="utf-8", errors="replace")
            sections = split_bundle_sections(raw)
            self.assertIn("cartobot/dodbot.py", sections)
            self.assertIn("cartobot/README.md", sections)
            self.assertIn("cartobot/render_map.py", sections)
            self.assertIn("cartobot/html_pages.py", sections)
            self.assertIn("cartobot/quotes.py", sections)

        dod_sec = sections["cartobot/dodbot.py"]
        ast_facts = extract_dodbot_ast_facts(
            dod_sec["content"],
            section_start_line=dod_sec["start_line"],
        )
        consts = ast_facts["constants"]
        cconsts = ast_facts["class_constants"]

        self.assertEqual(consts["COIN_VALUE"]["value"]["pp"], 500)
        self.assertEqual(len(consts["MENTAL_LINES"]["value"]), 22)
        self.assertEqual(len(consts["FAVOR_RANKS"]["value"]), 17)
        self.assertEqual(consts["HOME_ROOM"]["value"], "1730")
        self.assertEqual(consts["MAINLAND_ANCHOR"]["value"], "16928")
        self.assertEqual(consts["REOPEN_MARGIN"]["value"], 2)
        self.assertEqual(len(cconsts["Bot.EXP_PHRASES"]["value"]), 9)
        self.assertEqual(len(cconsts["Bot.STR_PHRASES"]["value"]), 9)

    def test_authoritative_cartobot_source3_manifest_and_files_are_verified(self) -> None:
        root = Path(__file__).resolve().parents[1]
        self.assertEqual(self.bundle_path.name, SOURCE3_MANIFEST_NAME)
        status = cartobot_3_source_status()
        self.assertTrue(status["cartobot_3_present"])
        self.assertEqual(status["cartobot_3_status"], "present_as_extracted_sources")

        verified = _verified_cartobot_3_sources(root)
        self.assertIsNotNone(verified, "Cartobot (3) manifest must verify")
        assert verified is not None
        manifest_path, manifest, sections = verified
        self.assertEqual(manifest_path, self.bundle_path)
        self.assertEqual(set(sections), {"cartobot/dodbot.py", "cartobot/README.md"})

        for entry in manifest["files"]:
            relpath = entry["path"]
            raw = (root / relpath).read_bytes()
            blob_header = b"blob " + str(len(raw)).encode("ascii") + bytes([0])
            blob_sha = hashlib.sha1(blob_header + raw).hexdigest()
            self.assertEqual(len(raw), entry["bytes"])
            self.assertEqual(blob_sha, entry["git_blob_sha1"])
            self.assertEqual(sections[relpath]["line_count"], entry["lines"])
            self.assertEqual(sections[relpath]["content"].encode("utf-8"), raw)

    def test_02_idempotent_import_provenance_isolation_and_persistence(self) -> None:
        km = KnowledgeManager(self.db, clock=self.clock)
        # Seed empirical baseline first and verify it remains intact & empirical
        emp_res = seed_empirical_log_knowledge(km)
        self.assertGreater(emp_res["claims_created"], 0)
        seed_res = seed_cartobot_knowledge(km)
        self.assertGreaterEqual(seed_res["claims_created"], 15)

        imp1 = km.import_cartobot_bundle(bundle_path=self.bundle_path)
        self.assertGreaterEqual(imp1["records_extracted"], 55)
        self.assertGreaterEqual(imp1["claims_created"], 55)
        self.assertEqual(imp1["claims_unchanged"], 0)
        manifest_hash = hashlib.sha256(self.bundle_path.read_bytes()).hexdigest()
        self.assertEqual(imp1["bundle_hash"], manifest_hash)
        self.assertEqual(
            imp1["effective_source_hash"],
            compute_cartobot_effective_source_hash(self.bundle_path, manifest_hash),
        )

        # Verify expected domains populated
        for expected_cat in (
            "currency",
            "banking",
            "shop",
            "supplies",
            "command_format",
            "threshold",
            "strategy",
            "navigation",
            "combat_mechanic",
            "mob_behavior",
            "survival",
            "equipment_rule",
            "deity_favor",
            "skill",
            "world_area",
            "transportation",
            "loot_and_gear",
            "world_hazard",
            "progression",
        ):
            self.assertIn(expected_cat, imp1["by_category"], f"Missing category {expected_cat}")

        # Verify excluded scaffolding is logged cleanly
        excluded_names = {x["file"] for x in EXCLUDED_SCAFFOLDING_FILES}
        self.assertIn("cartobot/render_map.py", excluded_names)
        self.assertIn("cartobot/html_pages.py", excluded_names)
        self.assertIn("cartobot/quotes.py", excluded_names)

        # Idempotent re-import produces 0 new claims and preserves exact count
        count_before = self.db.conn.execute(
            "SELECT COUNT(*) AS c FROM knowledge_claims WHERE active = 1"
        ).fetchone()["c"]
        imp2 = km.import_cartobot_bundle(bundle_path=self.bundle_path)
        self.assertEqual(imp2["claims_created"], 0)
        self.assertEqual(imp2["claims_unchanged"], imp1["records_extracted"])
        count_after = self.db.conn.execute(
            "SELECT COUNT(*) AS c FROM knowledge_claims WHERE active = 1"
        ).fetchone()["c"]
        self.assertEqual(count_before, count_after)

        # Strict provenance isolation across all Cartobot claims
        bundle_hash = imp1["bundle_hash"]
        all_cb = query_imported_cartobot_knowledge(self.db, limit=500)
        self.assertGreaterEqual(len(all_cb), 55)
        for c in all_cb:
            self.assertNotEqual(c["source_type"], "empirical")
            self.assertEqual(c["source_table"], "cartobot_source_bundle")
            meta = c.get("metadata") or {}
            self.assertFalse(bool(meta.get("verified_locally")))
            # Only records extracted from the current source bundle carry an
            # effective source fingerprint. Legacy seeded Cartobot claims share
            # the provenance table but are not falsely attributed to this bundle.
            if meta.get("import_key"):
                self.assertEqual(meta.get("effective_source_hash"), imp1["effective_source_hash"])
            self.assertIn(meta.get("knowledge_origin"), ("cartobot_tested", "documented", "inferred", "unverified"))

        # Check reconciled currency claim + inferred / unverified records
        coin_claims = query_imported_cartobot_knowledge(self.db, category="currency")
        self.assertTrue(any((not c["is_ambiguous"]) and c["effects"].get("coin_value_cp", {}).get("pp") == 500 for c in coin_claims))
        inferred = query_imported_cartobot_knowledge(self.db, origin="inferred")
        self.assertFalse(any("alignment pull estimator" in c["subject"].lower() for c in inferred))
        documented = query_imported_cartobot_knowledge(self.db, origin="documented")
        alignment = next(c for c in documented if c["subject"] == "victim alignment estimator")
        self.assertEqual(alignment["effects"]["divisor_when_abs_at_most_350"], 4)
        self.assertEqual(alignment["effects"]["divisor_when_abs_at_greater_350"], 20)
        flood_guard = next(c for c in documented if c["subject"] == "server flood guard")
        self.assertEqual(flood_guard["effects"]["repeat_trigger_count"], 10)
        self.assertEqual(flood_guard["effects"]["repeat_delay_seconds"], 5)
        unverified_bundle = [
            claim for claim in query_imported_cartobot_knowledge(self.db, origin="unverified")
            if (claim.get("metadata") or {}).get("import_key")
        ]
        self.assertEqual(unverified_bundle, [], "source3 bundle must not import source1-only unverified claims")

        # Check exact preserved values (#17013 scrolls, Sanctuary Lake, Scotia Paladin School)
        scotia = query_imported_cartobot_knowledge(self.db, category="world_hazard", vnum=30010)
        self.assertEqual(len(scotia), 1)
        self.assertEqual(scotia[0]["effects"]["avoid_until_level"], 50)
        self.assertEqual(scotia[0]["effects"]["effective_reopen_level"], 53)

        bm_shops = query_imported_cartobot_knowledge(self.db, category="shop", vnum=17013)
        self.assertEqual(len(bm_shops), 1)
        scribe = bm_shops[0]["effects"]["shops"]["17013"]["items"]
        self.assertEqual(scribe["scroll of identify"], 20)
        self.assertEqual(scribe["scroll of return"], 23)
        self.assertEqual(scribe["scroll of flying"], 16)
        hilorex = query_imported_cartobot_knowledge(self.db, category="service", vnum=1716)
        self.assertEqual(len(hilorex), 1)
        self.assertEqual(hilorex[0]["effects"]["food_cost_cp"], 1)

        # Confirm empirical baseline stayed empirical
        emp_count = self.db.conn.execute(
            "SELECT COUNT(*) AS c FROM knowledge_claims WHERE active = 1 AND source_type = 'empirical'"
        ).fetchone()["c"]
        self.assertGreater(emp_count, 0)

        # Reopen fresh BotDatabase on same path to confirm persistence across restarts
        self.db.close()
        self.db = BotDatabase(self.db_path, wall_clock=self.clock)
        summary = get_cartobot_import_summary(self.db)
        self.assertEqual(summary["verified_locally_true_count"], 0)
        self.assertNotIn("empirical", summary["by_source_type"])
        self.assertEqual(summary["ledger"]["importer_version"], CARTOBOT_IMPORTER_VERSION)
        self.assertEqual(summary["ledger"]["bundle_hash"], bundle_hash)
        self.assertGreaterEqual(summary["total_active_cartobot_claims"], 55)

        # AreaReadinessManager advisory query integration
        gate = CommandGate(self.db, lambda _c: asyncio.sleep(0, result=[]), clock=self.clock)
        surv = SurvivalPlanner(self.db, gate, clock=self.clock, wall_clock=self.clock)
        ar = AreaReadinessManager(self.db, bosses=BossEngine(self.db, gate, surv))
        lake_adv = ar.get_cartobot_advisories_for_vnum(9742, player_level=20)
        self.assertEqual(len(lake_adv), 1)
        self.assertTrue(lake_adv[0]["advisory_active"])
        self.assertFalse(lake_adv[0]["verified_locally"])
        self.assertEqual(lake_adv[0]["avoid_until_level"], 999)
        scotia_advisory = get_cartobot_avoid_advisory_for_vnum(self.db, 30010, player_level=47)
        self.assertEqual(len(scotia_advisory), 1)
        self.assertTrue(scotia_advisory[0]["advisory_active"])
        self.assertEqual(scotia_advisory[0]["effective_reopen_level"], 53)
        scotia_reopened = get_cartobot_avoid_advisory_for_vnum(self.db, 30010, player_level=53)
        self.assertEqual(len(scotia_reopened), 1)
        self.assertFalse(scotia_reopened[0]["advisory_active"])
        jihad = query_imported_cartobot_knowledge(self.db, category="world_hazard", vnum=5631)
        self.assertEqual(len(jihad), 1)
        self.assertEqual(jihad[0]["effects"]["avoid_until_level"], 99)
        self.assertTrue(get_cartobot_avoid_advisory_for_vnum(self.db, 5631, player_level=50)[0]["advisory_active"])
        self.assertFalse(get_cartobot_avoid_advisory_for_vnum(self.db, 5631, player_level=101)[0]["advisory_active"])
        sands = query_imported_cartobot_knowledge(self.db, category="world_hazard", vnum=6300)
        self.assertEqual(len(sands), 1)
        self.assertEqual(sands[0]["effects"]["effective_reopen_level"], 46)
        self.assertTrue(get_cartobot_avoid_advisory_for_vnum(self.db, 6300, player_level=45)[0]["advisory_active"])
        self.assertFalse(get_cartobot_avoid_advisory_for_vnum(self.db, 6300, player_level=46)[0]["advisory_active"])
        crow_marsh = query_imported_cartobot_knowledge(self.db, category="world_hazard", vnum=21084)
        self.assertEqual(len(crow_marsh), 1)
        self.assertEqual(crow_marsh[0]["effects"]["avoid_until_level"], 999)

    def test_03_upgraded_runtime_parsers_and_evaluators(self) -> None:
        # 1. Native DoD shop list format (README L8258-8263)
        gate = CommandGate(self.db, lambda _c: asyncio.sleep(0, result=[]), clock=self.clock)
        surv = SurvivalPlanner(self.db, gate, clock=self.clock, wall_clock=self.clock)
        parsed, unknown = parse_shop_list_output(
            [
                "[Lv Price] Item",
                "31 A healing potion ......... [8 cp 3 sp]",
                "[ 5   20 cp] a scroll of identify",
            ]
        )
        self.assertEqual(unknown, [])
        self.assertEqual(len(parsed), 2)
        self.assertEqual(parsed[0]["item_name"], "A healing potion")
        self.assertEqual(parsed[0]["level"], 31)
        self.assertEqual(parsed[0]["price"], 38)
        self.assertEqual(parsed[0]["currency"], "copper")
        self.assertEqual(parsed[1]["item_name"], "a scroll of identify")
        self.assertEqual(parsed[1]["price"], 20)

        # 2. Equipment hit roll / damage roll / moves scoring
        eq = EquipmentManager(self.db, gate, surv)
        ev = eq.score_item(
            {
                "name": "Staff of the Wanderer",
                "wear_location": "wield",
                "item_type": "weapon",
                "identified": True,
                "stats": [
                    ("hit roll", "2"),
                    ("damage roll", "3"),
                    ("moves", "100"),
                ],
            }
        )
        # hitroll*4 (8) + damroll*4 (12) + mv*0.15 (15) = 35.0
        self.assertTrue(ev.identified)
        self.assertTrue(ev.usable)
        self.assertIn("mv", ev.breakdown)
        self.assertGreaterEqual(ev.score, 30.0)

        # 3. Supplies prose mental state & deity favor parsing
        sup = SuppliesManager(self.db, gate, wall_clock=self.clock)
        self.assertEqual(parse_mental_state_line("You are a Supreme Entity."), 100)
        self.assertEqual(parse_mental_state_line("You are completely messed up!"), -100)
        f_parsed = parse_favor_rank("Aer'isalia feels honored toward you.")
        self.assertIsNotNone(f_parsed)
        self.assertEqual(f_parsed["rank"], "honored")
        stats = sup.parse_score_stats(
            [
                "You are a Supreme Entity.",
                "Aer'isalia feels honored toward you.",
            ]
        )
        self.assertEqual(stats["mental_state"], 100)
        self.assertEqual(stats["favor"], f_parsed["approx_score"])
        self.assertEqual(self.db.get_kv("favor_rank"), "honored")

        # 4. Expanded SMAUG HALLUC_RE patterns (standalone inventory/floor fake items & cues)
        for hline in (
            "The ground... seems to be squirming beneath your feet.",
            "Something is terribly wrong...",
            "Those damn little fairies keep laughing at you!",
            "(Glowing) the solution to cold fusion",
            "an event horizen",
            "the thermodynamic quantity entropy",
            "your left hand",
        ):
            self.assertIsNotNone(HALLUC_RE.search(hline), f"Missed hallucination line: {hline}")

        # 5. Consider phrase specificity & full Cartobot EXP/STR tiers
        boss = BossEngine(self.db, gate, surv)
        sc_slight, exp1, str1 = boss.score_consider_parts("A guard is more experienced and looks slightly stronger than you.")
        self.assertTrue(exp1 and str1)
        self.assertEqual(sc_slight, 3)  # +2 ("more experienced") + 1 ("slightly stronger", NOT +2 "stronger")
        sc_fort, exp2, str2 = boss.score_consider_parts("A knight is far more experienced and built like a fortress!")
        self.assertTrue(exp2 and str2)
        self.assertEqual(sc_fort, 7)  # +3 ("far more experienced") + 4 ("built like a fortress")
        tier_luck, _, far_luck, _ = boss.evaluate_consider(
            "An archon is extremely experienced and requires a lot of luck and equipment to take down."
        )
        self.assertTrue(far_luck)
        self.assertEqual(tier_luck, "far_stronger")



if __name__ == "__main__":
    unittest.main()
