"""Unit and build verification tests for unified KnowledgeRepository and dod_master.db."""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import sqlite3
import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path

from dod_bot_pkg.brain import BotBrain
from dod_bot_pkg.config import BotConfig
from dod_bot_pkg.db import BotDatabase
from dod_bot_pkg.db_import_verify import sha256_file, verify_staged_database_readonly
from dod_bot_pkg.knowledge_access import (
    VALID_SELLER_CATEGORIES,
    KnowledgeRepository,
    classify_seller_category,
    get_repository_knowledge_status,
    get_repository_mob_prior,
    get_repository_room_telemetry,
    is_safe_readonly_select_sql,
)
from dod_bot_pkg.repository_knowledge import (
    LEDGER_KEY,
    import_cartobot_repository_archive,
    rebuild_search_index,
)
from scripts.build_master_db import build_master_database

ROOT_DIR = Path(__file__).resolve().parent.parent


class RepositoryKnowledgeTests(unittest.TestCase):
    def test_is_safe_readonly_select_sql_enforces_strict_whitelist(self) -> None:
        self.assertTrue(is_safe_readonly_select_sql("SELECT area, vnum_min FROM cartobot_areas"))
        self.assertTrue(
            is_safe_readonly_select_sql(
                "WITH cte AS (SELECT selected_column FROM tbl) SELECT * FROM cte"
            )
        )
        # Ensure column names containing substrings like 'update' or 'delete' are not falsely blocked if outside keywords
        self.assertTrue(is_safe_readonly_select_sql("SELECT updated_at FROM skills LIMIT 5"))

        rejected = (
            "",
            "   ",
            "SELECT 1; DROP TABLE skills",
            "SELECT 1 -- comment",
            "SELECT /* comment */ 1",
            "WITH x AS (SELECT 1) DELETE FROM skills",
            "INSERT INTO bot_kv VALUES ('a', 'b', '')",
            "UPDATE skills SET level = 1",
            "DELETE FROM skills",
            "PRAGMA writable_schema = ON",
            "ATTACH DATABASE '/tmp/x.db' AS x",
            "VACUUM",
            "SELECT 'unclosed string",
            'SELECT "unclosed ident',
            "SELECT 1\x00",
        )
        for bad in rejected:
            with self.subTest(sql=bad):
                self.assertFalse(is_safe_readonly_select_sql(bad))

    def test_run_template_sqlite_authorizer_blocks_mutations_and_permits_select(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db = BotDatabase(Path(td) / "tpl.db")
            try:
                db._ensure_search_fts()
                db.upsert_area(
                    name="Testia",
                    raw_line="Author | Testia | 5 | 1-10 |",
                    level_range="1-10",
                    avg_mob_level=5,
                    rec_min_level=1,
                    rec_max_level=10,
                    author="TestAuthor",
                )
                db.conn.execute(
                    "INSERT INTO squishums_query_templates (query_key, description, sql_text) VALUES (?, ?, ?)",
                    ("good_area", "Safe area select", "SELECT name, level_range FROM areas WHERE name = :name"),
                )
                # Inject a malicious SQL payload directly into DB bypassing check to verify authorizer / gate
                db.conn.execute(
                    "INSERT INTO squishums_query_templates (query_key, description, sql_text) VALUES (?, ?, ?)",
                    ("bad_write", "Mutation attempt", "DELETE FROM areas"),
                )
                # Also simulate a sneaky WITH CTE that attempts PRAGMA/DDL or function side-effect
                db.conn.execute(
                    "INSERT INTO squishums_query_templates (query_key, description, sql_text) VALUES (?, ?, ?)",
                    ("bad_cte", "CTE mutation", "WITH t AS (SELECT 1) UPDATE areas SET name='hacked'"),
                )
                db.conn.commit()

                repo = KnowledgeRepository(db)
                rows = repo.run_template("good_area", {"name": "Testia"})
                self.assertEqual(len(rows), 1)
                self.assertEqual(rows[0]["level_range"], "1-10")

                self.assertEqual(repo.run_template("bad_write"), [])
                self.assertEqual(repo.run_template("bad_cte"), [])
                # Verify authorizer was cleanly reset afterwards
                self.assertEqual(db.conn.execute("SELECT COUNT(*) FROM areas").fetchone()[0], 1)
            finally:
                db.close()

    def test_classify_seller_category_preserves_all_seven_distinctions(self) -> None:
        self.assertEqual(classify_seller_category("Sold by Nestor"), "npc_shop")
        self.assertEqual(classify_seller_category("Sold by player"), "player_sold")
        self.assertEqual(classify_seller_category("Sold by Gangien"), "gangien_sold")
        self.assertEqual(classify_seller_category("Lying about in room #1731"), "floor_found")
        self.assertEqual(classify_seller_category("Dropped by Yigos"), "mob_dropped")
        self.assertEqual(classify_seller_category("Quest reward from Clerk"), "quest_reward")
        self.assertEqual(classify_seller_category("Mysterious origin"), "unknown")
        self.assertEqual(
            VALID_SELLER_CATEGORIES,
            {
                "npc_shop",
                "player_sold",
                "gangien_sold",
                "floor_found",
                "mob_dropped",
                "quest_reward",
                "unknown",
            },
        )

    def test_archive_import_and_fts5_search_and_telemetry(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db = BotDatabase(Path(td) / "arch.db")
            try:
                res = import_cartobot_repository_archive(db, root_dir=ROOT_DIR)
                self.assertEqual(res["status"], "imported")
                rebuild_search_index(db)

                repo = KnowledgeRepository(db)
                self.assertTrue(repo.available)
                self.assertEqual(get_repository_knowledge_status(db)["status"], "ready")

                telem = get_repository_room_telemetry(db)
                self.assertTrue(any(v.get("archive_death_room") for v in telem.values()))
                self.assertTrue(any((v.get("archive_visit_count") or 0) > 0 for v in telem.values()))

                area_rows = repo.run_template("area_by_name", {"pattern": "%Hobgoblin%"})
                self.assertTrue(any("hobgoblin" in str(r["area"]).lower() for r in area_rows))

                npc_items = repo.get_item_sources("scroll", seller_category="npc_shop", limit=10)
                if npc_items:
                    self.assertFalse(npc_items[0]["equip_eligible"])
                    self.assertEqual(npc_items[0]["provenance"], "cartobot_historical_archive")

                # Second import should be unchanged
                self.assertEqual(
                    import_cartobot_repository_archive(db, root_dir=ROOT_DIR)["status"],
                    "unchanged",
                )
            finally:
                db.close()

    def test_missing_archive_reports_unavailable_or_cached(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db = BotDatabase(Path(td) / "empty.db")
            try:
                self.assertEqual(
                    import_cartobot_repository_archive(db, root_dir=td)["status"],
                    "unavailable",
                )
                self.assertEqual(get_repository_knowledge_status(db)["status"], "not_imported")
                db.set_kv(
                    LEDGER_KEY,
                    {
                        "importer_version": "cartobot_repository_archive_v2",
                        "archive_sha256": "abc",
                        "snapshot_id": "snap-1",
                        "source_files": 1,
                        "source_units": 1,
                        "map_assets": 0,
                        "records": {},
                    },
                )
                cached = import_cartobot_repository_archive(db, root_dir=td)
                self.assertEqual(cached["status"], "cached")
                self.assertEqual(cached["snapshot_id"], "snap-1")
            finally:
                db.close()

    def test_reproducible_master_db_build_and_brain_readiness_gating(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp_dir = Path(td)
            built_path = tmp_dir / "master.db"
            source3_path = tmp_dir / "cartobot-dodbot-source3_2.py"
            source3_path.write_text(
                "class Bot:\n"
                "    def step(self):\n"
                "        return True\n",
                encoding="utf-8",
            )
            # The repository archive supplies map/room assets; the configured
            # standalone source3 file supplies canonical current Bot code provenance.
            with patch.dict(os.environ, {"SQUISHUMS_CARTOBOT3_SOURCE": str(source3_path)}):
                build_res = build_master_database(
                    output_path=built_path,
                    root_dir=ROOT_DIR,
                    backup_existing=False,
                )
                self.assertTrue(build_res["ok"])
                sha_before = sha256_file(built_path)

                ro_verify = verify_staged_database_readonly(built_path)
                self.assertTrue(ro_verify["ok"])
                self.assertEqual(ro_verify["quick_check"], "ok")
                self.assertEqual(ro_verify["integrity_check"], "ok")
                self.assertEqual(sha256_file(built_path), sha_before)

                # Test BotBrain readiness on an isolated copy so built_path stays byte-clean.
                brain_copy = tmp_dir / "brain_copy.db"
                shutil.copy2(built_path, brain_copy)
                brain = BotBrain(BotConfig(db_path=str(brain_copy)), require_populated_knowledge=True)
                try:
                    kr = brain.inspect_persistent_knowledge()
                    self.assertEqual(
                        kr["status"], "ready",
                        f"missing={kr['missing']} counts={kr['counts']} ledger={brain.db.get_kv('cartobot_bundle_import_ledger')}",
                    )
                    self.assertTrue(kr["ready"])
                    self.assertEqual(kr["missing"], [])
                    self.assertGreaterEqual(kr["counts"]["skills"], 1394)
                    self.assertEqual(kr["counts"]["skills_classes"], 13)
                    self.assertGreaterEqual(kr["counts"]["quest_catalog"], 70)
                    self.assertGreaterEqual(kr["counts"]["areas"], 155)
                    self.assertGreaterEqual(kr["counts"]["cartobot_rooms"], 2587)
                    self.assertGreaterEqual(kr["counts"]["squishums_search_documents"], 11600)

                    # Verify FTS5 & template queries from runtime KnowledgeRepository.
                    cls_hits = brain.knowledge_repo.search("magic missile", domain="class_skills", class_name="Mage", level=1)
                    self.assertTrue(cls_hits)
                    quest_hits = brain.knowledge_repo.search("Hobgoblin", domain="quests")
                    self.assertTrue(quest_hits)
                finally:
                    brain.db.close()

                # Verify unpopulated DB reports non-ready and blocks autonomous start.
                empty_db_path = tmp_dir / "empty_brain.db"
                empty_brain = BotBrain(
                    BotConfig(db_path=str(empty_db_path)),
                    require_populated_knowledge=True,
                    simulation_isolated=True,
                    sim_transport_send=lambda _cmd: True,
                )
                try:
                    empty_kr = empty_brain.inspect_persistent_knowledge()
                    self.assertIn(empty_kr["status"], {"empty", "partial"})
                    self.assertFalse(empty_kr["ready"])
                    self.assertGreater(len(empty_kr["missing"]), 0)
                    empty_brain.kill_switch_active = False
                    empty_brain.start_autonomous_if_ready()
                    self.assertIsNone(empty_brain._startup_task)
                    self.assertTrue(empty_brain.kill_switch_active)
                    self.assertIn("incomplete", empty_brain.panel_alert.lower())
                finally:
                    empty_brain.db.close()

if __name__ == "__main__":
    unittest.main()
