"""Regression test: HEAD is the active snapshot alias, not a missing Git-ref namespace."""
import sqlite3
import tempfile
import unittest
from pathlib import Path

from scripts.ingest_repository_knowledge import verify


class TestRepositoryIngestionVerification(unittest.TestCase):
    def test_head_ref_is_verified_against_active_manifest(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "knowledge.db"
            conn = sqlite3.connect(path)
            conn.executescript("""
            CREATE TABLE botbrain_knowledge_index_manifest(
              source_table TEXT,source_rows INTEGER,indexed_rows INTEGER,
              empty_or_nontext_rows INTEGER,binary_asset_values INTEGER);
            INSERT INTO botbrain_knowledge_index_manifest VALUES('example',1,1,0,0);
            CREATE TABLE botbrain_knowledge_binary_assets(id INTEGER);
            CREATE TABLE botbrain_repository_files(source_path TEXT);
            INSERT INTO botbrain_repository_files VALUES('example.py');
            CREATE TABLE botbrain_repository_index_state(
              singleton INTEGER,git_commit TEXT,tracked_files INTEGER,indexed_text_files INTEGER,
              indexed_binary_files INTEGER,excluded_files INTEGER,text_chunks INTEGER,
              archive_entries INTEGER,indexed_at_utc TEXT);
            INSERT INTO botbrain_repository_index_state VALUES(1,'commit-1',1,1,0,0,1,0,'now');
            CREATE TABLE botbrain_repository_ref_state(
              ref_name TEXT,git_commit TEXT,tracked_files INTEGER,indexed_text_files INTEGER,
              indexed_binary_files INTEGER,excluded_files INTEGER,text_chunks INTEGER,archive_entries INTEGER);
            INSERT INTO botbrain_repository_ref_state VALUES('HEAD','commit-1',1,1,0,0,1,0);
            CREATE TABLE botbrain_repository_blobs(id INTEGER);
            CREATE TABLE botbrain_repository_chunks(id INTEGER);
            CREATE TABLE botbrain_repository_fts(id INTEGER);
            CREATE TABLE cartobot_repository_sources(id INTEGER);
            CREATE TABLE cartobot_repository_records(id INTEGER);
            CREATE TABLE cartobot_repository_map_assets(
              asset_path TEXT,byte_size INTEGER,content_sha256 TEXT);
            CREATE TABLE squishums_search_documents(id INTEGER);
            CREATE TABLE squishums_search_fts(id INTEGER);
            CREATE TABLE squishums_query_templates(id INTEGER);
            """)
            conn.commit()
            conn.close()

            report = verify(path)
            repo = report["repository_index"]
            self.assertTrue(repo["active_ref"]["complete"])
            self.assertTrue(repo["all_refs_complete"])
            self.assertEqual(repo["refs"][0]["ref_name"], "HEAD")
            self.assertEqual(repo["refs"][0]["manifest_tracked_files"], 1)
            self.assertTrue(repo["refs"][0]["complete"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
