"""Synthetic, offline tests for Issue #2 persistent knowledge retrieval.

These fixtures do not represent live gameplay or live server verification.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import unittest

from dod_bot_pkg.persistent_knowledge import PersistentKnowledgeStore
from dod_bot_pkg.planner import TaskPlanner


class TestPersistentKnowledgeStore(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript("""
        CREATE TABLE issue2_ingestion_sources(source_id INTEGER PRIMARY KEY,source_kind TEXT,source_path TEXT,source_sha256 TEXT,source_bytes INTEGER,source_commit TEXT,source_snapshot_sha256 TEXT,captured_at_utc TEXT);
        INSERT INTO issue2_ingestion_sources VALUES(1,'operational_base_database','private/dod_master.db','basehash',100,NULL,NULL,'2026-12-30T00:00:00Z');
        INSERT INTO issue2_ingestion_sources VALUES(2,'cartobot_snapshot_database','candidate/destination.db','capturehash',200,'commit123','snap123','2026-12-30T00:00:00Z');
        CREATE TABLE issue2_cartobot_records(record_id INTEGER PRIMARY KEY,dataset TEXT,source_table TEXT,source_record_key TEXT,record_sha256 TEXT,area_name TEXT,room_vnum INTEGER,entity_name TEXT,payload_json TEXT);
        CREATE TABLE issue2_cartobot_assets(asset_id TEXT PRIMARY KEY,source_id INTEGER,source_path TEXT,source_sha256 TEXT,byte_size INTEGER,media_type TEXT,asset_format TEXT,width INTEGER,height INTEGER,area_slug TEXT,area_name TEXT,room_vnum INTEGER,location_status TEXT,metadata_json TEXT,provenance TEXT,source_commit TEXT,content BLOB);
        CREATE TABLE mob_drops(mob_name TEXT,item_name TEXT,drop_count TEXT,last_seen TEXT);
        INSERT INTO mob_drops VALUES('an orc thief','an orc ring','4','2026-12-29');
        CREATE TABLE help_topics(primary_keyword TEXT,min_level TEXT,aliases_json TEXT,keywords_raw TEXT,body_plain TEXT,captured_at TEXT);
        INSERT INTO help_topics VALUES('FIREBALL','10','[]','fireball','Costs 20 mana','2026-12-29');
        CREATE TABLE skills(class TEXT,type TEXT,level TEXT,name TEXT,adept_pct TEXT,updated_at TEXT);
        INSERT INTO skills VALUES('Mage','Spell','10','fireball','95','2026-12-29');
        CREATE TABLE quest_catalog(id TEXT,title TEXT,keyword TEXT,story_text TEXT);
        INSERT INTO quest_catalog VALUES('1','Goblin Quest','GOBLIN','Find the goblin cave');
        CREATE TABLE quest_givers(room_key TEXT,mob_name TEXT,area TEXT,trigger_text TEXT);
        CREATE TABLE npc_instructions(id TEXT,npc TEXT,text TEXT,phrase TEXT,context TEXT,used TEXT,outcome TEXT);
        CREATE TABLE shops(shop_key TEXT,shopkeeper TEXT,room_key TEXT,room_vnum INTEGER,area TEXT);
        CREATE TABLE shop_items(id INTEGER,shop_key TEXT,item_name TEXT,price TEXT,currency TEXT);
        INSERT INTO issue2_cartobot_records VALUES
          (1,'cartobot_areas','cartobot_areas','area:arravale','a','Arravale',NULL,'Arravale',json_object('area','Arravale','slug','arravale')),
          (2,'cartobot_rooms','cartobot_rooms','room:100','b','Arravale',100,'Old Road',json_object('vnum',100,'area','Arravale','name','Old Road')),
          (3,'cartobot_mobs','cartobot_mobs','mob:orc-thief','c',NULL,NULL,'an orc thief',json_object('mob_line','an orc thief','keyword','orc','kill_level',12,'wins',1,'deaths',3)),
          (4,'cartobot_exits','cartobot_exits','edge:1','d',NULL,NULL,'south',json_object('from_vnum',100,'to_vnum',101,'direction','south','is_incomplete',0,'is_locked',0));
        """)
        blob = b"<svg>sample</svg>"
        self.conn.execute(
            "INSERT INTO issue2_cartobot_assets VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            ("asset-1",2,"maps/arravale.svg",hashlib.sha256(blob).hexdigest(),len(blob),
             "image/svg+xml","svg",None,None,"arravale","Arravale",None,
             "exact_area_room_unspecified","{}","repository_asset","commit123",blob),
        )
        self.conn.commit()
        self.store = PersistentKnowledgeStore(self.conn)

    def tearDown(self):
        self.conn.close()

    def test_read_only_area_room_mob_context_and_provenance(self):
        self.assertEqual(self.store.get_area("Arravale")["payload"]["area"], "Arravale")
        self.assertEqual(self.store.get_room(100)["payload"]["name"], "Old Road")
        guidance = self.store.mob_guidance("orc thief", character_level=4)
        self.assertTrue(guidance["matched"])
        self.assertTrue(guidance["advisory_caution"])
        self.assertEqual(guidance["policy"], "secondary_planner_tiebreak_only_never_autonomous_exclusion")
        ctx = self.store.decision_context(area="Arravale", room_vnum=100, target_mob="orc thief", level=4)
        self.assertTrue(ctx["cautions"])
        self.assertEqual(ctx["provenance"]["capture_source_commit"], "commit123")

    def test_binary_asset_retrieval_verifies_sha256(self):
        row = self.store.get_map_assets(area="Arravale")[0]
        asset = self.store.get_asset(row["asset_id"])
        self.assertTrue(asset["retrieval_verified"])
        self.assertEqual(asset["content"], b"<svg>sample</svg>")

    def test_route_is_evidence_only_and_never_send_authorized(self):
        route = self.store.find_route(100, 101)
        self.assertTrue(route["found"])
        self.assertEqual(route["directions"], ["south"])
        self.assertFalse(route["locally_reconciled"])
        self.assertEqual(route["command_authorization"], "not_authorized_by_archive_route")

    def test_help_skills_quests_drops_and_zero_shops(self):
        self.assertEqual(self.store.search_drops("orc")[0]["item_name"], "an orc ring")
        self.assertEqual(self.store.search_help_topics("fireball")[0]["primary_keyword"], "FIREBALL")
        self.assertEqual(self.store.search_skills("fireball", class_name="Mage")[0]["name"], "fireball")
        self.assertEqual(self.store.search_quests("goblin")[0]["title"], "Goblin Quest")
        shops = self.store.search_shops("")
        self.assertTrue(shops["available"])
        self.assertEqual(shops["source_table_counts"], {"shops": 0, "shop_items": 0})


class TestPlannerPersistentArchiveIntegration(unittest.TestCase):
    def test_planner_uses_archive_guidance_as_secondary_tiebreak_only(self):
        planner = TaskPlanner.__new__(TaskPlanner)
        class FakeStore:
            def mob_guidance(self, mob_name, *, character_level=None):
                return {"matched":True,"advisory_caution":True,"mob_name":mob_name,
                        "policy":"secondary_planner_tiebreak_only_never_autonomous_exclusion"}
        planner.persistent_knowledge = FakeStore()
        result = planner._persistent_archive_mob_guidance("an orc thief", {"level": 4})
        self.assertTrue(result["advisory_caution"])
        self.assertEqual(result["policy"], "secondary_planner_tiebreak_only_never_autonomous_exclusion")


if __name__ == "__main__":
    unittest.main(verbosity=2)
