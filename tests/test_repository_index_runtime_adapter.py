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
        INSERT INTO cartobot_items VALUES('item-2','a bag of seeds','sold',NULL,'Town of Knat',80061,'The Dart Board','1 sp 3 cp',NULL,NULL,NULL,'{}','snapshot-1','now');
        INSERT INTO cartobot_items VALUES('item-3','ankheg chitin','dropped by an ankheg','an ankheg','Arravale',21000,'Crossroads','2 looted',NULL,NULL,NULL,'{}','snapshot-1','now');
        CREATE TABLE cartobot_exits(id INTEGER PRIMARY KEY,from_vnum INTEGER,direction TEXT,to_vnum INTEGER,is_locked INTEGER,is_incomplete INTEGER,raw_token TEXT,conflict_status TEXT,local_verified INTEGER,last_verified_ts TEXT);
        INSERT INTO cartobot_exits VALUES(1,21000,'south',21001,0,0,'south->21001','unverified',0,NULL);
        CREATE TABLE cartobot_passages(passage_key TEXT PRIMARY KEY,destination TEXT,price_text TEXT,npc_name TEXT,from_vnum INTEGER,taken_flag INTEGER,snapshot_id TEXT,updated_at TEXT);
        INSERT INTO cartobot_passages VALUES('passage-1','Blackmoor','1 electrum','drarec',2207,1,'snapshot-1','now');
        CREATE TABLE cartobot_discrepancies(discrepancy_id TEXT PRIMARY KEY,category TEXT,vnum INTEGER,room_key TEXT,direction TEXT,local_value TEXT,cartobot_value TEXT,resolution_status TEXT,evidence_raw TEXT,detected_at_utc TEXT,resolved_at_utc TEXT);
        INSERT INTO cartobot_discrepancies VALUES('missing_local_exit:21000:south','missing_local_exit',21000,NULL,'south',NULL,'#21001','open',NULL,'now',NULL);
        CREATE TABLE quest_catalog(id INTEGER PRIMARY KEY,title TEXT,keyword TEXT,story_text TEXT);
        CREATE TABLE world_knowledge_entries(id INTEGER PRIMARY KEY,entry_key TEXT,category TEXT,name TEXT,source_topic TEXT,source_sha256 TEXT,summary TEXT,structured_json TEXT,provenance TEXT,confidence REAL,updated_at TEXT);
        INSERT INTO world_knowledge_entries VALUES(1,'quest:kill_yigos','quest','Kill Yigos','KILL YIGOS','sha-quest','Hobgoblin Keep Quest','{"quest_name":"Kill Yigos","min_level":5,"max_level":8}','documented',0.75,'now');
        CREATE TABLE help_topics(primary_keyword TEXT PRIMARY KEY,min_level INTEGER,aliases_json TEXT,keywords_raw TEXT,body_raw_ansi TEXT,body_plain TEXT,hlist_level_seen INTEGER,captured_at TEXT);
        INSERT INTO help_topics VALUES('KILL YIGOS',5,'[]','Yigos','', 'Hobgoblin Keep Quest: Kill Yigos in the keep.',5,'now');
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

    def test_vendor_stock_and_prices_fall_back_to_cartobot_items(self):
        shops = self.store.search_shops("Knat")
        self.assertTrue(shops["populated"])
        self.assertEqual(shops["shops"][0]["room_vnum"], 80061)
        self.assertIsNone(shops["shops"][0]["shopkeeper"])
        self.assertFalse(shops["shops"][0]["shopkeeper_identified"])
        self.assertEqual(shops["shop_items"][0]["price_text"], "1 sp 3 cp")
        prices = self.store.search_prices("seeds")
        self.assertEqual(prices[0]["price_text"], "1 sp 3 cp")
        self.assertEqual(prices[0]["evidence_class"], "historical_cartobot_vendor_price")

    def test_quest_help_is_retrievable_when_structured_quest_catalogue_is_empty(self):
        quests = self.store.search_quests("Yigos")
        self.assertEqual(quests[0]["quest_name"], "Kill Yigos")
        self.assertIn("Hobgoblin Keep", quests[0]["story_text"])
        self.assertEqual(quests[0]["source_sha256"], "sha-quest")
        self.assertEqual(quests[0]["evidence_class"], "quest_help_reference_not_active_quest_state")

    def test_drop_passage_and_discrepancy_retrieval(self):
        drops = self.store.search_drops("ankheg")
        self.assertEqual(drops[0]["item_name"], "ankheg chitin")
        self.assertEqual(drops[0]["drop_count"], 2)
        passages = self.store.search_passages("Blackmoor")
        self.assertEqual(passages[0]["npc_name"], "drarec")
        self.assertEqual(passages[0]["command_authorization"], "requires_live_room_and_npc_reconciliation")
        discrepancies = self.store.search_discrepancies(room_vnum=21000)
        self.assertEqual(discrepancies[0]["category"], "missing_local_exit")
        self.assertEqual(discrepancies[0]["command_authorization"], "not_authorized")

    def test_decision_context_exposes_local_map_discrepancies(self):
        context = self.store.decision_context(area="Arravale", room_vnum=21000)
        self.assertEqual(context["cartobot_discrepancies"][0]["vnum"], 21000)
        self.assertEqual(context["cartobot_exit_candidates"][0]["payload"]["from_vnum"], 21000)

    def test_empty_legacy_tables_do_not_mask_populated_repository_index(self):
        self.conn.executescript("""
        CREATE TABLE issue2_cartobot_records(
            record_id INTEGER PRIMARY KEY,dataset TEXT,source_table TEXT,
            source_record_key TEXT,record_sha256 TEXT,area_name TEXT,
            room_vnum INTEGER,entity_name TEXT,payload_json TEXT
        );
        CREATE TABLE issue2_cartobot_assets(
            asset_id TEXT PRIMARY KEY,source_id INTEGER,source_path TEXT,
            source_sha256 TEXT,byte_size INTEGER,media_type TEXT,asset_format TEXT,
            width INTEGER,height INTEGER,metadata_json TEXT,content BLOB
        );
        """)
        self.assertEqual(self.store.get_area("Arravale")["payload"]["area"], "Arravale")
        self.assertEqual(self.store.get_room(21000)["payload"]["name"], "Crossroads")
        assets = self.store.get_map_assets(area="arravale")
        self.assertEqual(assets[0]["asset_id"], "maps/arravale.svg")
        self.assertTrue(self.store.get_asset("maps/arravale.svg")["retrieval_verified"])
        route = self.store.find_route(21000, 21001)
        self.assertEqual(route["directions"], ["south"])

    def test_normalized_shop_results_preserve_separate_historical_vendor_hints(self):
        self.conn.executescript("""
        CREATE TABLE shops(
            shop_key TEXT PRIMARY KEY,shopkeeper TEXT NOT NULL,room_key TEXT,
            room_vnum INTEGER,area TEXT,raw_list_text TEXT,updated_at TEXT NOT NULL
        );
        CREATE TABLE shop_items(
            id INTEGER PRIMARY KEY AUTOINCREMENT,shop_key TEXT NOT NULL,item_name TEXT NOT NULL,
            price INTEGER NOT NULL,currency TEXT NOT NULL DEFAULT 'gold',level INTEGER,
            qty_text TEXT,raw_line TEXT NOT NULL,updated_at TEXT NOT NULL
        );
        INSERT INTO shops VALUES('live-shop','Knat Merchant','live-room',80060,'Town of Knat','live list','now');
        INSERT INTO shop_items(shop_key,item_name,price,currency,raw_line,updated_at)
            VALUES('live-shop','fresh bread',2,'copper','fresh bread 2 copper','now');
        """)
        result = self.store.search_shops("Knat")
        self.assertEqual([shop["shop_key"] for shop in result["shops"]], ["live-shop"])
        self.assertEqual([item["item_name"] for item in result["shop_items"]], ["fresh bread"])
        self.assertTrue(result["historical_populated"])
        self.assertEqual(result["historical_shops"][0]["room_vnum"], 80061)
        self.assertIsNone(result["historical_shops"][0]["shopkeeper"])
        self.assertEqual(result["historical_shop_items"][0]["item_name"], "a bag of seeds")
        self.assertEqual(
            result["historical_shop_items"][0]["verification_status"], "not_live_verified"
        )
        self.assertEqual(
            result["historical_evidence_class"], "historical_cartobot_vendor_stock"
        )

    def test_populated_normalized_table_does_not_hide_legacy_only_records(self):
        self.conn.execute("""
            CREATE TABLE issue2_cartobot_records(
                record_id INTEGER PRIMARY KEY,dataset TEXT,source_table TEXT,
                source_record_key TEXT,record_sha256 TEXT,area_name TEXT,
                room_vnum INTEGER,entity_name TEXT,payload_json TEXT
            )
        """)
        self.conn.execute(
            "INSERT INTO issue2_cartobot_records VALUES(?,?,?,?,?,?,?,?,?)",
            (1, "cartobot_mobs", "cartobot_mobs", "legacy-orc", "sha-orc",
             "Arravale", 21002, "orc warrior",
             '{"mob_line":"An orc warrior stands here.","keyword":"orc","kill_level":12}'),
        )
        mobs = self.store.search_mobs("orc")
        self.assertEqual(mobs[0]["source_record_key"], "legacy-orc")
        self.assertEqual(mobs[0]["payload"]["kill_level"], 12)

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
