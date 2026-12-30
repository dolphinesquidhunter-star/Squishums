"""Unit tests for strict read-only operational gameplay DB verification."""
from __future__ import annotations
import sqlite3
import tempfile
import unittest
from pathlib import Path
from dod_bot_pkg.db import BotDatabase
from dod_bot_pkg.db_verify import EXPECTED_SKILL_CLASSES, verify_staged_database_readonly

NOW = "2026-12-30T00:00:00Z"

def _populate_operational_fixture(db: BotDatabase, *, omit_class: str | None = None) -> None:
    c = db.conn
    c.execute("INSERT INTO help_topics(primary_keyword,min_level,aliases_json,keywords_raw,body_plain) VALUES(?,?,?,?,?)", ("train",0,"[]","train","Use train."))
    c.execute("INSERT INTO areas(name,raw_line,captured_at) VALUES(?,?,?)", ("Knat","Knat",""+NOW))
    c.execute("INSERT INTO rooms(room_key,vnum,title,area,first_seen,last_seen) VALUES(?,?,?,?,?,?)", ("1::Knat::Knat",1,"Knat","Knat",NOW,NOW))
    c.execute("INSERT INTO mobs(name,first_seen,last_seen) VALUES(?,?,?)", ("Knat shopkeeper",NOW,NOW))
    c.execute("INSERT INTO items(item_key,name,keywords,first_seen,last_seen) VALUES(?,?,?,?,?)", ("food::food::1::1","food","food",NOW,NOW))
    c.execute("INSERT INTO quests(name,raw_line,captured_at) VALUES(?,?,?)", ("starter","starter quest",NOW))
    c.execute("INSERT INTO quest_catalog(title,keyword,raw_text,created_at,updated_at) VALUES(?,?,?,?,?)", ("Starter","starter","Starter quest guide",NOW,NOW))
    c.execute("INSERT INTO quest_givers(room_key,mob_name,area,trigger_text,updated_at) VALUES(?,?,?,?,?)", ("1::Knat::Knat","Knat shopkeeper","Knat","quest",NOW))
    c.execute("INSERT INTO shops(shop_key,shopkeeper,updated_at) VALUES(?,?,?)", ("1::Knat::Knat::Knat shopkeeper","Knat shopkeeper",NOW))
    c.execute("INSERT INTO shop_items(shop_key,item_name,price,raw_line,updated_at) VALUES(?,?,?,?,?)", ("1::Knat::Knat::Knat shopkeeper","food",1,"food 1 copper",NOW))
    for index, cls in enumerate(sorted(EXPECTED_SKILL_CLASSES), start=1):
        if cls == omit_class:
            continue
        c.execute("INSERT INTO skills(class,type,level,name,adept_pct,updated_at) VALUES(?,?,?,?,?,?)", (cls,"skill",1,f"{cls} skill",85,NOW))
        c.execute("INSERT INTO class_crawl_status(class_name,class_index,status,updated_at) VALUES(?,?,?,?)", (cls,index,"done",NOW))
    c.commit()

class DbVerifyTests(unittest.TestCase):
    def test_populated_gameplay_db_passes_readonly_check_without_mutation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "dod_master.db"
            db = BotDatabase(db_path)
            db.conn.execute("UPDATE character_state SET char_name=?, level=?, class_name=? WHERE id=1", ("Loriska",5,"Cleric"))
            _populate_operational_fixture(db)
            db.close()
            before = db_path.stat().st_mtime_ns
            result = verify_staged_database_readonly(db_path)
            self.assertTrue(result["ok"], result)
            self.assertEqual(result["quick_check"], "ok")
            self.assertEqual(result["integrity_check"], "ok")
            self.assertEqual(len(result["sha256"]),64)
            self.assertEqual(result["missing_core_tables"],[])
            self.assertGreaterEqual(result["matching_schema_table_count"],100)
            self.assertEqual(result["readonly_summary"]["character_state"]["char_name"],"Loriska")
            self.assertEqual(set(result["completed_slist_classes"]),set(EXPECTED_SKILL_CLASSES))
            self.assertEqual(before,db_path.stat().st_mtime_ns)

    def test_empty_shell_is_rejected_even_when_schema_is_valid(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path=Path(tmp)/"empty.db"
            db=BotDatabase(db_path);db.close()
            result=verify_staged_database_readonly(db_path)
            self.assertFalse(result["ok"])
            self.assertIn("not a fully populated gameplay-knowledge database",result["error"])
            self.assertIn("help_topics",result["missing_populated_tables"])
            self.assertEqual(len(result["missing_skill_classes"]),13)

    def test_missing_class_slist_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path=Path(tmp)/"incomplete.db"
            db=BotDatabase(db_path);_populate_operational_fixture(db,omit_class="warrior");db.close()
            result=verify_staged_database_readonly(db_path)
            self.assertFalse(result["ok"])
            self.assertIn("warrior",result["missing_skill_classes"])
            self.assertIn("warrior",result["incomplete_slist_classes"])

    def test_rejects_non_sqlite_and_non_squishums_sqlite(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bad=Path(tmp)/"not_a_db.db";bad.write_bytes(b"not sqlite content at all"*20)
            result=verify_staged_database_readonly(bad)
            self.assertFalse(result["ok"]);self.assertIn("SQLite format 3",result["error"])
            foreign=Path(tmp)/"foreign.db";conn=sqlite3.connect(foreign)
            conn.execute("CREATE TABLE unrelated (id INTEGER PRIMARY KEY,val TEXT)");conn.commit();conn.close()
            result=verify_staged_database_readonly(foreign)
            self.assertFalse(result["ok"]);self.assertIn("missing core Squishums tables",result["error"])

if __name__ == "__main__":
    unittest.main()
