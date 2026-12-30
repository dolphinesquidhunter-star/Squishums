from __future__ import annotations
import importlib.util
import sqlite3
import subprocess
import tempfile
import unittest
import zipfile
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "build_unified_knowledge_index.py"
spec = importlib.util.spec_from_file_location("build_unified_knowledge_index", SCRIPT)
indexer = importlib.util.module_from_spec(spec)
assert spec and spec.loader
spec.loader.exec_module(indexer)


class TestDatabaseIndex(unittest.TestCase):
    def test_all_rows_indexed_provenance_preserved_and_secrets_excluded(self):
        db = sqlite3.connect(":memory:")
        db.row_factory = sqlite3.Row
        db.executescript("""
          CREATE TABLE knowledge_claims(id INTEGER PRIMARY KEY, subject TEXT,
            claim_summary TEXT, password TEXT, source_text TEXT);
          INSERT INTO knowledge_claims VALUES
            (1,'orc thief','The orc thief lunges from shadows.','DO_NOT_INDEX',
             'Observed. password=not-a-real-secret');
          INSERT INTO knowledge_claims VALUES
            (2,'ankheg','Ankheg has a strong burst attack.','ANOTHER_SECRET','Clean record.');
          CREATE TABLE raw_logs(id INTEGER PRIMARY KEY, plain_text TEXT, raw_b64 TEXT);
          INSERT INTO raw_logs VALUES(1,'You have been killed by an ankheg.','c2VjcmV0');
        """)
        result=indexer.build_database_index(db, force=True)
        self.assertEqual(result["source_tables"], 2)
        self.assertEqual(result["source_rows"], 3)
        self.assertEqual(result["indexed_rows"], 3)
        self.assertEqual(result["empty_or_nontext_rows"], 0)
        record=db.execute("SELECT source_table,source_key,content FROM botbrain_knowledge_fts "
                          "WHERE source_table='knowledge_claims' AND source_key='id=1'").fetchone()
        self.assertEqual(record[0], "knowledge_claims")
        self.assertEqual(record[1], "id=1")
        self.assertIn("orc thief", record[2])
        self.assertIn("[REDACTED]", record[2])
        self.assertNotIn("DO_NOT_INDEX", record[2])
        self.assertNotIn("not-a-real-secret", record[2])
        excluded=db.execute("SELECT excluded_columns_json FROM botbrain_knowledge_index_manifest "
                            "WHERE source_table='raw_logs'").fetchone()[0]
        self.assertIn("raw_b64", excluded)
        self.assertGreaterEqual(db.execute(
          "SELECT COUNT(*) FROM botbrain_knowledge_fts WHERE botbrain_knowledge_fts MATCH 'ankheg'"
        ).fetchone()[0], 2)
        db.close()


class TestRepositoryIndex(unittest.TestCase):
    def test_tracked_file_disposition_archives_and_exact_binary_assets(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            subprocess.run(["git","init","-q"],cwd=root,check=True)
            subprocess.run(["git","config","user.email","index@example.invalid"],cwd=root,check=True)
            subprocess.run(["git","config","user.name","Index Test"],cwd=root,check=True)
            (root/"README.md").write_text("Dawn of Demise. Ankheg hazard.\n",encoding="utf-8")
            (root/"knowledge").mkdir()
            (root/"knowledge"/"capture.jsonl").write_text(
                '{"room":1716,"mob":"orc thief","visits":150}\n',encoding="utf-8")
            (root/"dod_bot_pkg").mkdir()
            (root/"dod_bot_pkg"/"planner.py").write_text(
                "def planner(): return 'implementation only'\n",encoding="utf-8")
            (root/".env.example").write_text(
                "PASSWORD=example-placeholder\nDOD_BRIDGE_HOST=127.0.0.1\n",encoding="utf-8")
            (root/".env.local").write_text("PASSWORD=real-secret-do-not-index\n",encoding="utf-8")
            (root/"dod_local_credentials.example.json").write_text(
                '{"password":"replace-me"}\n',encoding="utf-8")
            (root/"dod_local_credentials.json").write_text(
                '{"password":"real-secret-do-not-index"}\n',encoding="utf-8")
            (root/"maps").mkdir()
            image_bytes=b"\x89PNG\r\n\x1a\nFAKE-MAP-BYTES"
            (root/"maps"/"town.png").write_bytes(image_bytes)
            nested_archive = __import__("io").BytesIO()
            with zipfile.ZipFile(nested_archive,"w") as nested:
                nested.writestr("nested/guide.txt","Nested archive: ankheg also burrows.\n")
            with zipfile.ZipFile(root/"source.zip","w") as zf:
                zf.writestr("archive/guide.txt","Guide: ankheg is dangerous.\n")
                zf.writestr(".env","PASSWORD=archive-secret\n")
                zf.writestr("maps/inside.png",b"\x89PNG\r\n\x1a\ninner-map")
                zf.writestr("nested.zip",nested_archive.getvalue())
            subprocess.run(["git","add","-A"],cwd=root,check=True)
            subprocess.run(["git","commit","-qm","fixture"],cwd=root,check=True)
            db=sqlite3.connect(":memory:")
            indexer.build_database_index(db,force=True)
            report=indexer.ingest_repository(db,root)
            self.assertEqual(report["tracked_files"],9)
            self.assertEqual(report["unaccounted_files"],0)
            rows={r[0]:r for r in db.execute(
              "SELECT source_path,category,disposition,byte_size,content_sha256 "
              "FROM botbrain_repository_files WHERE instr(source_path,'!')=0")}
            self.assertEqual(len(rows),9)
            self.assertEqual(rows[".env.local"][2],"excluded")
            self.assertEqual(rows["dod_local_credentials.json"][2],"excluded")
            self.assertEqual(rows[".env.example"][2],"indexed_text")
            self.assertEqual(rows["dod_local_credentials.example.json"][2],"indexed_text")
            self.assertEqual(rows["dod_bot_pkg/planner.py"][1],"engineering_source")
            self.assertEqual(rows["knowledge/capture.jsonl"][1],"captured_gameplay_knowledge")
            stored=db.execute("SELECT content FROM botbrain_repository_blobs WHERE content_sha256=?",
                              (rows["maps/town.png"][4],)).fetchone()[0]
            self.assertEqual(stored,image_bytes)
            hits=db.execute("SELECT source_path,archive_entry FROM botbrain_repository_fts "
                            "WHERE botbrain_repository_fts MATCH 'ankheg'").fetchall()
            self.assertTrue(any(r[0]=="README.md" for r in hits))
            self.assertTrue(any(r[0]=="source.zip" and r[1]=="archive/guide.txt" for r in hits))
            self.assertTrue(any(r[0]=="source.zip" and r[1]=="nested.zip!nested/guide.txt" for r in hits))
            self.assertTrue(any(r[0]=="source.zip" and r[1]=="maps/inside.png" for r in db.execute(
              "SELECT source_path,archive_entry FROM botbrain_repository_fts "
              "WHERE category='archive_member_asset'")))
            inner_image=db.execute(
              "SELECT content FROM botbrain_repository_blobs "
              "WHERE first_source_path='source.zip!maps/inside.png'"
            ).fetchone()[0]
            self.assertEqual(inner_image,b"\x89PNG\r\n\x1a\ninner-map")
            template=db.execute("SELECT content FROM botbrain_repository_fts "
                                "WHERE source_path='.env.example'").fetchone()[0]
            self.assertIn("[REDACTED]",template)
            self.assertNotIn("example-placeholder",template)
            credential_example=db.execute(
              "SELECT content FROM botbrain_repository_fts "
              "WHERE source_path='dod_local_credentials.example.json'"
            ).fetchone()[0]
            self.assertIn("[REDACTED]",credential_example)
            self.assertNotIn("replace-me",credential_example)
            self.assertIsNone(db.execute(
              "SELECT 1 FROM botbrain_repository_blobs WHERE first_source_path='.env.local'"
            ).fetchone())
            self.assertEqual(db.execute(
              "SELECT tracked_files FROM botbrain_repository_index_state").fetchone()[0],9)
            db.close()

    def test_additional_git_ref_indexes_branch_only_gameplay_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            subprocess.run(["git","init","-q"],cwd=root,check=True)
            subprocess.run(["git","config","user.email","refs@example.invalid"],cwd=root,check=True)
            subprocess.run(["git","config","user.name","Git Ref Test"],cwd=root,check=True)
            (root/"README.md").write_text("Main branch readme.\n",encoding="utf-8")
            subprocess.run(["git","add","-A"],cwd=root,check=True)
            subprocess.run(["git","commit","-qm","main"],cwd=root,check=True)
            subprocess.run(["git","branch","archivebranch"],cwd=root,check=True)
            subprocess.run(["git","branch","aliasmain"],cwd=root,check=True)
            subprocess.run(["git","checkout","-q","archivebranch"],cwd=root,check=True)
            (root/"knowledge").mkdir()
            unique=b'{"mob":"ankheg","danger":"high","deaths":3}\n'
            (root/"knowledge"/"branch-only.jsonl").write_bytes(unique)
            subprocess.run(["git","add","-A"],cwd=root,check=True)
            subprocess.run(["git","commit","-qm","capture only on archive branch"],cwd=root,check=True)
            archive_commit=subprocess.run(
                ["git","rev-parse","HEAD"],cwd=root,check=True,text=True,capture_output=True
            ).stdout.strip()
            subprocess.run(["git","checkout","-q","master"],cwd=root,check=True)

            db=sqlite3.connect(":memory:")
            indexer.build_database_index(db,force=True)
            active=indexer.ingest_repository(db,root)
            refs=indexer.ingest_repository_refs(db,root,refs=["archivebranch","aliasmain"])
            self.assertEqual(active["tracked_files"],1)
            self.assertEqual(refs["refs"],2)
            self.assertEqual(refs["tracked_files"],3)
            self.assertEqual(db.execute(
              "SELECT git_commit FROM botbrain_repository_ref_state WHERE ref_name='archivebranch'"
            ).fetchone()[0],archive_commit)
            row=db.execute(
              "SELECT category,content_sha256,git_blob_sha FROM botbrain_repository_files "
              "WHERE source_path='@gitref/archivebranch/knowledge/branch-only.jsonl'"
            ).fetchone()
            self.assertEqual(row[0],"captured_gameplay_knowledge")
            self.assertEqual(row[1],indexer.digest(unique))
            stored=db.execute(
              "SELECT content FROM botbrain_repository_blobs WHERE content_sha256=?",(row[1],)
            ).fetchone()[0]
            self.assertEqual(stored,unique)
            hits=db.execute(
              "SELECT source_path FROM botbrain_repository_fts "
              "WHERE botbrain_repository_fts MATCH 'ankheg'"
            ).fetchall()
            self.assertTrue(any(x[0]=="@gitref/archivebranch/knowledge/branch-only.jsonl" for x in hits))
            alias_row=db.execute(
              "SELECT git_commit,content_sha256 FROM botbrain_repository_files "
              "WHERE source_path='@gitref/aliasmain/README.md'"
            ).fetchone()
            self.assertIsNotNone(alias_row)
            self.assertEqual(alias_row[0],indexer.git(root,"rev-parse","aliasmain"))
            db.close()

    def test_database_binary_blobs_are_preserved_and_manifested(self):
        db=sqlite3.connect(":memory:")
        db.row_factory=sqlite3.Row
        image=b"\x89PNG\r\n\x1a\nembedded-source-db-asset"
        db.execute(
            "CREATE TABLE map_asset_rows(id INTEGER PRIMARY KEY,area TEXT,asset_content BLOB,raw_b64 TEXT)"
        )
        db.execute(
            "INSERT INTO map_asset_rows VALUES(1,'Blackmoor',?,'must-not-index')",
            (sqlite3.Binary(image),),
        )
        result=indexer.build_database_index(db,force=True)
        self.assertEqual(result["source_rows"],1)
        self.assertEqual(result["indexed_rows"],1)
        self.assertEqual(result["binary_asset_values"],1)
        asset=db.execute(
            "SELECT source_table,source_key,source_column,content_sha256,byte_size,media_type,content "
            "FROM botbrain_knowledge_binary_assets"
        ).fetchone()
        self.assertEqual(asset["source_table"],"map_asset_rows")
        self.assertEqual(asset["source_key"],"id=1")
        self.assertEqual(asset["source_column"],"asset_content")
        self.assertEqual(asset["content"],image)
        self.assertEqual(asset["content_sha256"],indexer.digest(image))
        self.assertEqual(asset["media_type"],"image/png")
        manifest=db.execute(
            "SELECT source_rows,indexed_rows,empty_or_nontext_rows,binary_asset_values "
            "FROM botbrain_knowledge_index_manifest WHERE source_table='map_asset_rows'"
        ).fetchone()
        self.assertEqual(tuple(manifest),(1,1,0,1))
        self.assertNotIn("must-not-index",db.execute(
            "SELECT content FROM botbrain_knowledge_fts WHERE source_table='map_asset_rows'"
        ).fetchone()[0])
        db.close()

    def test_secret_paths_and_safe_templates(self):
        self.assertEqual(indexer.classify(".env")[1],"excluded")
        self.assertEqual(indexer.classify(".env.production")[1],"excluded")
        self.assertEqual(indexer.classify(".env.example")[1],"indexed_text")
        self.assertEqual(indexer.classify("dod_local_credentials.example.json")[1],"indexed_text")
        self.assertEqual(indexer.classify("private_data/player.json")[1],"excluded")


if __name__=="__main__":
    unittest.main(verbosity=2)
