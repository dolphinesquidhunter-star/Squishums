"""End-to-end offline ingestion tests for captured help and class SLIST knowledge."""
from pathlib import Path
import unittest
from dod_bot_pkg.db import BotDatabase
from dod_bot_pkg.egg_importer import import_egg_knowledge, parse_egg_file
from dod_bot_pkg.slist_importer import import_slist_capture, parse_slist_capture
ROOT=Path(__file__).resolve().parents[1]

class TestCapturedGameplayCatalogueIngestion(unittest.TestCase):
    def test_egg_parser_accounts_for_captured_help_sweep(self):
        parsed=parse_egg_file((ROOT/"egg.txt").read_text(encoding="utf-8",errors="replace"))
        self.assertEqual(parsed["hlist_declared_total"],822)
        self.assertEqual(parsed["sweeper_declared_total"],822)
        self.assertGreaterEqual(len(parsed["hlist_entries"]),800)
        self.assertGreaterEqual(len(parsed["help_entries"]),800)
    def test_egg_import_populates_help_tables(self):
        db=BotDatabase(":memory:")
        try:
            result=import_egg_knowledge(db,egg_path=ROOT/"egg.txt",run_indexers=False)
            self.assertGreaterEqual(db.conn.execute("SELECT COUNT(*) FROM help_topics").fetchone()[0],800)
            hlist_count=db.conn.execute("SELECT COUNT(*) FROM hlist_manifest").fetchone()[0]
            self.assertGreaterEqual(hlist_count,800)
            status_rows=db.conn.execute("SELECT COALESCE(NULLIF(status,''),'unclassified'),COUNT(*) FROM hlist_manifest GROUP BY COALESCE(NULLIF(status,''),'unclassified')").fetchall()
            self.assertEqual(sum(int(row[1]) for row in status_rows),hlist_count)
            self.assertNotIn("unclassified",{str(row[0]) for row in status_rows})
            self.assertIsInstance(result,dict)
        finally: db.close()
    def test_slist_capture_covers_class_outputs_and_preserves_provenance(self):
        capture=ROOT/"2026-12-20#23-05-18.txt"
        parsed=parse_slist_capture(capture.read_text(encoding="utf-8",errors="replace"))
        self.assertGreaterEqual(parsed["entry_count"],1000)
        self.assertGreaterEqual(len(parsed["classes"]),12)
        self.assertIn("cleric",parsed["classes"]); self.assertIn("psionicist",parsed["classes"])
        db=BotDatabase(":memory:")
        try:
            first=import_slist_capture(db,capture)
            count_before=db.conn.execute("SELECT COUNT(*) FROM skills").fetchone()[0]
            evidence_before=db.conn.execute("SELECT COUNT(*) FROM slist_skill_source_evidence").fetchone()[0]
            second=import_slist_capture(db,capture)
            count_after=db.conn.execute("SELECT COUNT(*) FROM skills").fetchone()[0]
            evidence_after=db.conn.execute("SELECT COUNT(*) FROM slist_skill_source_evidence").fetchone()[0]
            self.assertEqual(first["skill_rows"],second["skill_rows"])
            self.assertEqual(count_before,count_after); self.assertEqual(evidence_before,evidence_after)
            self.assertGreaterEqual(count_after,1000); self.assertGreaterEqual(first["class_count"],12)
            self.assertGreaterEqual(evidence_after,1000)
        finally: db.close()
if __name__=="__main__": unittest.main(verbosity=2)
