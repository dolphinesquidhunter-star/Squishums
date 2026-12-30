"""Unit tests for strictly read-only database verification."""

from __future__ import annotations

import sqlite3
import tempfile
import unittest
import zipfile
from pathlib import Path

from dod_bot_pkg.db import BotDatabase
from dod_bot_pkg.db_import_verify import (
    extract_db_archive_safely,
    verify_staged_database_readonly,
)


class DbVerifyTests(unittest.TestCase):
    def test_valid_squishums_db_passes_readonly_check_without_mutation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "dod_master.db"
            db = BotDatabase(db_path)
            db.conn.execute(
                "UPDATE character_state SET char_name=?, level=?, class_name=? WHERE id=1",
                ("Loriska", 5, "Cleric"),
            )
            db.conn.commit()
            db.close()

            mtime_before = db_path.stat().st_mtime_ns
            res = verify_staged_database_readonly(db_path)
            mtime_after = db_path.stat().st_mtime_ns

            self.assertTrue(res["ok"], res)
            self.assertEqual(res["quick_check"], "ok")
            self.assertEqual(res["integrity_check"], "ok")
            self.assertEqual(len(res["sha256"]), 64)
            self.assertEqual(res["missing_core_tables"], [])
            self.assertGreaterEqual(res["matching_schema_table_count"], 100)
            self.assertEqual(
                res["readonly_summary"]["character_state"]["char_name"],
                "Loriska",
            )
            self.assertEqual(mtime_before, mtime_after)

    def test_rejects_non_sqlite_and_non_squishums_sqlite(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bad_bytes = Path(tmp) / "not_a_db.db"
            bad_bytes.write_bytes(b"not sqlite content at all" * 20)
            res_bad = verify_staged_database_readonly(bad_bytes)
            self.assertFalse(res_bad["ok"])
            self.assertIn("SQLite format 3", res_bad["error"])

            foreign_db = Path(tmp) / "foreign.db"
            conn = sqlite3.connect(foreign_db)
            conn.execute("CREATE TABLE unrelated (id INTEGER PRIMARY KEY, val TEXT)")
            conn.commit()
            conn.close()
            res_foreign = verify_staged_database_readonly(foreign_db)
            self.assertFalse(res_foreign["ok"])
            self.assertIn("missing core Squishums tables", res_foreign["error"])

