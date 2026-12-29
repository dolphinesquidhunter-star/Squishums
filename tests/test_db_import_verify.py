"""Unit tests for read-only staged DB verification and zip-slip-safe archive extraction."""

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


class DbImportVerifyTests(unittest.TestCase):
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

    def test_extract_zip_safely_and_rejects_zip_slip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            good_db = tmp_dir / "orig.db"
            db = BotDatabase(good_db)
            db.close()

            safe_zip = tmp_dir / "good.zip"
            with zipfile.ZipFile(safe_zip, "w") as zf:
                zf.write(good_db, arcname="nested/dod_master.db")

            stage1 = tmp_dir / "stage1"
            ext_ok = extract_db_archive_safely(safe_zip, stage1)
            self.assertTrue(ext_ok["ok"], ext_ok)
            self.assertTrue((stage1 / "dod_master.db").is_file())
            ver = verify_staged_database_readonly(ext_ok["db_path"])
            self.assertTrue(ver["ok"], ver)

            evil_zip = tmp_dir / "evil.zip"
            with zipfile.ZipFile(evil_zip, "w") as zf:
                zf.writestr("../escape.db", b"SQLite format 3\x00" + b"\x00" * 100)

            stage2 = tmp_dir / "stage2"
            ext_bad = extract_db_archive_safely(evil_zip, stage2)
            self.assertFalse(ext_bad["ok"])
            self.assertIn("Unsafe", ext_bad["error"])

    def test_consolidate_staged_wal_snapshot_preserves_wal_records(self) -> None:
        from dod_bot_pkg.db_import_verify import consolidate_staged_wal_snapshot
        import shutil

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            src_dir = tmp_dir / "src"
            src_dir.mkdir()
            src_db = src_dir / "dod_master.db"
            db = BotDatabase(src_db)
            db.close()

            # Write a WAL-mode update WITHOUT closing or checkpointing yet
            conn = sqlite3.connect(src_db)
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA wal_autocheckpoint=0")
            conn.execute(
                "UPDATE character_state SET char_name=?, level=? WHERE id=1",
                ("WalLoriska", 42),
            )
            conn.commit()

            stage_dir = tmp_dir / "stage"
            stage_dir.mkdir()
            shutil.copy2(src_db, stage_dir / "dod_master.db")
            wal_file = src_dir / "dod_master.db-wal"
            self.assertTrue(wal_file.is_file() and wal_file.stat().st_size > 0)
            shutil.copy2(wal_file, stage_dir / "dod_master.db-wal")
            conn.close()

            snap = consolidate_staged_wal_snapshot(stage_dir / "dod_master.db")
            self.assertTrue(snap["ok"], snap)
            self.assertTrue(snap["wal_checkpointed"])

            ver = verify_staged_database_readonly(stage_dir / "dod_master.db")
            self.assertTrue(ver["ok"], ver)
            self.assertEqual(
                ver["readonly_summary"]["character_state"]["char_name"],
                "WalLoriska",
            )
            self.assertEqual(ver["readonly_summary"]["character_state"]["level"], 42)


if __name__ == "__main__":
    unittest.main()
