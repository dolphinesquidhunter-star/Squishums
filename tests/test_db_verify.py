"""Unit tests for strictly read-only database verification."""
from __future__ import annotations
import sqlite3
import tempfile
import unittest
from pathlib import Path
from dod_bot_pkg.db import BotDatabase
from dod_bot_pkg.db_verify import verify_staged_database_readonly

class DbVerifyTests(unittest.TestCase):
    def test_valid_squishums_db_passes_readonly_check_without_mutation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "dod_master.db"
            db = BotDatabase(db_path)
            db.conn.execute("UPDATE character_state SET char_name=?, level=?, class_name=? WHERE id=1", ("Loriska", 5, "Cleric"))
            db.conn.commit()
            db.close()
            before = db_path.stat().st_mtime_ns
            result = verify_staged_database_readonly(db_path)
            self.assertTrue(result["ok"], result)
            self.assertEqual(result["quick_check"], "ok")
            self.assertEqual(result["integrity_check"], "ok")
            self.assertEqual(len(result["sha256"]), 64)
            self.assertEqual(result["missing_core_tables"], [])
            self.assertGreaterEqual(result["matching_schema_table_count"], 100)
            self.assertEqual(result["readonly_summary"]["character_state"]["char_name"], "Loriska")
            self.assertEqual(before, db_path.stat().st_mtime_ns)

    def test_rejects_non_sqlite_and_non_squishums_sqlite(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bad = Path(tmp) / "not_a_db.db"
            bad.write_bytes(b"not sqlite content at all" * 20)
            result = verify_staged_database_readonly(bad)
            self.assertFalse(result["ok"])
            self.assertIn("SQLite format 3", result["error"])
            foreign = Path(tmp) / "foreign.db"
            conn = sqlite3.connect(foreign)
            conn.execute("CREATE TABLE unrelated (id INTEGER PRIMARY KEY, val TEXT)")
            conn.commit()
            conn.close()
            result = verify_staged_database_readonly(foreign)
            self.assertFalse(result["ok"])
            self.assertIn("missing core Squishums tables", result["error"])

if __name__ == "__main__":
    unittest.main()
