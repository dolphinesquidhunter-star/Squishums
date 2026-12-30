"""Regression tests for the Cartobot repository-index runtime schema."""
from __future__ import annotations

import hashlib
import sqlite3
import unittest

from dod_bot_pkg.persistent_knowledge import PersistentKnowledgeStore


class TestRepositoryIndexRuntimeAdapter(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript("""
        CREATE TABLE cartobot_areas(area TEXT PRIMARY KEY,slug TEXT,vnum_min INTEGER,vnum_max INTEGER,room_count INTEGER,unexplored_exits INTEGER,danger_rooms INTEGER,status_text TEXT,dot_url TEXT,html_url TEXT,snapshot_id TEXT,updated_at TEXT);
        INSERT INTO cartobot_areas VALUES('Arravale','arravale',21000,21214,120,2,0,'captured',NULL,NULL,'snapshot-1','now');
        CREATE TABLE cartobot_rooms(vnum INTEGER PRIMARY KEY,name TEXT,area TEXT,area_slug TEXT,flags TEXT,visits INTEGER,raw_exits TEXT,snapshot_id TEXT,reconciled_status TEXT,reconciled_at_utc TEXT);
        INSERT INTO cartobot_rooms VALUES(21000,'Crossroads','Arravale','arravale','','3','south->21001','snapshot-1','cartobot_only','now');
        CREATE TABLE cartobot_mobs(mob_key TEXT PRIMARY KEY,mob_line TEXT,keyword TEXT,kill_level INTEGER,wins INTEGER,flees INTEGER,deaths INTEGER,notes TEXT,guessed_areas_json TEXT,snapshot_id TEXT,updated_at TEXT);
        INSERT INTO cartobot_mobs VALUES('mob-1','A kobold guard stands here.','kobold',8,2,0,1,'','[]','snapshot-1','now');
        CREATE TABLE cartobot_items(item_key TEXT PRIMARY KEY,item_name TEXT,how_obtained TEXT,mob_source TEXT,area_name TEXT,room_vnum INTEGER,room_title TEXT,price_text TEXT,price_copper INTEGER,loot_count INTEGER,identified_text TEXT,structured_stats_json TEXT,snapshot_id TEXT,updated_at TEXT);
        INSERT INTO cartobot_items VALUES('item-1','a healing potion','shop','Knat','Arravale',21000,'Crossroads','10 copper',10,0,NULL,'{}','snapshot-1','now');
        CREATE TABLE cartobot_exits(id INTEGER PRIMARY KEY,from_vnum INTEGER,direction TEXT,to_vnum INTEGER,is_locked INTEGER,is_incomplete INTEGER,raw_token TEXT,conflict_status TEXT,local_verified INTEGER,last_verified_ts TEXT);
        INSERT INTO cartobot_exits VALUES(1,21000,'south',21001,0,0,'south->21001','unverified',0,NULL);
        CREATE TABLE cartobot_repository_map_assets(asset_path TEXT PRIMARY KEY,asset_type TEXT,area_slug TEXT,source_url TEXT,panel TEXT,heading TEXT,content_sha256 TEXT,byte_size INTEGER,content BLOB,snapshot_id TEXT,imported_at_utc TEXT);
        """)
        blob = b'<svg><title>Arravale</title></svg>'
        self.conn.execute(
            "INSERT INTO cartobot_repository_map_assets VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            ("maps/arravale.svg","svg","arravale",None,"main","Arravale",
             hashlib.sha256(blob).hexdigest(),len(blob),blob,"snapshot-1","now"),
        )
        self.store = PersistentKnowledgeStore(self.conn)

    def tearDown(self):
        self.conn.close()

    def test_structured_cartobot_tables_are_retrievable(self):
        self.assertEqual(self.store.get_area("Arravale")["payload"]["area"], "Arravale")
        self.assertEqual(self.store.get_room(21000)["payload"]["name"], "Crossroads")
        self.assertEqual(self.store.search_mobs("kobold")[0]["payload"]["kill_level"], 8)
        self.assertEqual(self.store.search_items("potion")[0]["payload"]["price_copper"], 10)

    def test_route_remains_advisory_and_not_command_authorized(self):
        route = self.store.find_route(21000, 21001)
        self.assertEqual(route["directions"], ["south"])
        self.assertFalse(route["locally_reconciled"])
        self.assertEqual(route["command_authorization"], "not_authorized_by_archive_route")

    def test_repository_map_assets_are_addressable_and_hash_verified(self):
        rows = self.store.get_map_assets(area="arravale")
        self.assertEqual(rows[0]["asset_id"], "maps/arravale.svg")
        asset = self.store.get_asset(rows[0]["asset_id"])
        self.assertTrue(asset["retrieval_verified"])
        self.assertEqual(asset["content"], b'<svg><title>Arravale</title></svg>')


if __name__ == "__main__":
    unittest.main(verbosity=2)
