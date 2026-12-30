"""Synthetic, offline tests for Issue #2 persistent knowledge retrieval.

These fixtures do not represent live gameplay or live server verification.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from dod_bot_pkg.brain import BotBrain
from dod_bot_pkg.command_gate import CommandGate
from dod_bot_pkg.config import BotConfig
from dod_bot_pkg.db import BotDatabase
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

    def test_read_only_sidecar_connection_does_not_mutate_database(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "archive.db"
            target = sqlite3.connect(path)
            self.conn.backup(target)
            target.close()
            before = hashlib.sha256(path.read_bytes()).hexdigest()
            sidecar = PersistentKnowledgeStore(path)
            try:
                self.assertTrue(sidecar.available)
                self.assertEqual(sidecar.get_room(100)["payload"]["name"], "Old Road")
                self.assertEqual(sidecar.conn.execute("PRAGMA query_only").fetchone()[0], 1)
                with self.assertRaises(sqlite3.OperationalError):
                    sidecar.conn.execute(
                        "INSERT INTO issue2_cartobot_records "
                        "(record_id,dataset,source_table,source_record_key,record_sha256,payload_json) "
                        "VALUES (99,'x','x','x','x','{}')"
                    )
            finally:
                sidecar.close()
            self.assertEqual(before, hashlib.sha256(path.read_bytes()).hexdigest())

    def test_extended_decision_context_retrieves_classes_spells_prices_shops_drops_quests_trainers(self):
        ctx = self.store.decision_context(
            area="Arravale", room_vnum=100, target_mob="orc thief",
            class_name="Mage", level=4,
        )
        self.assertEqual(ctx["class_skills"][0]["class"], "Mage")
        self.assertTrue(ctx["spells"])
        self.assertIn("Mage", ctx["class_catalogue"]["classes"])
        self.assertEqual(ctx["drops"][0]["item_name"], "an orc ring")
        self.assertEqual(ctx["quests"], [])  # No Arravale-linked quest is present in this fixture.
        self.assertEqual(self.store.search_quests("goblin")[0]["title"], "Goblin Quest")
        self.assertEqual(ctx["shops"]["source_table_counts"], {"shops": 0, "shop_items": 0})
        self.assertEqual(ctx["prices"], [])
        self.assertIn("npc_instructions_rows", ctx["trainers"]["coverage"])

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
        self.assertEqual(self.store.search_prices("healing potion"), [])
        self.assertTrue(self.store.search_spells("fireball", class_name="Mage")["spells"])
        self.assertIn("Mage", self.store.search_classes("Mage")["classes"])


class TestPlannerPersistentArchiveIntegration(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript("""
            CREATE TABLE issue2_ingestion_sources(
              source_id INTEGER PRIMARY KEY,source_kind TEXT,source_path TEXT,
              source_sha256 TEXT,source_bytes INTEGER,source_commit TEXT,
              source_snapshot_sha256 TEXT,captured_at_utc TEXT
            );
            INSERT INTO issue2_ingestion_sources VALUES
              (1,'cartobot_snapshot_database','capture.db','hash',100,'fixture','snapshot','now');
            CREATE TABLE issue2_cartobot_records(
              record_id INTEGER PRIMARY KEY,dataset TEXT,source_table TEXT,
              source_record_key TEXT,record_sha256 TEXT,area_name TEXT,room_vnum INTEGER,
              entity_name TEXT,payload_json TEXT
            );
            CREATE TABLE issue2_cartobot_assets(
              asset_id TEXT PRIMARY KEY,source_id INTEGER,source_path TEXT,source_sha256 TEXT,
              byte_size INTEGER,media_type TEXT,asset_format TEXT,width INTEGER,height INTEGER,
              area_slug TEXT,area_name TEXT,room_vnum INTEGER,location_status TEXT,
              metadata_json TEXT,provenance TEXT,source_commit TEXT,content BLOB
            );
            INSERT INTO issue2_cartobot_records VALUES
              (1,'cartobot_mobs','cartobot_mobs','mob:orc','sha','Arravale',100,'an orc thief',
               '{"mob_line":"an orc thief","keyword":"orc thief","kill_level":12,"wins":1,"deaths":3}');
        """)
        self.store = PersistentKnowledgeStore(self.conn)

    def tearDown(self):
        self.conn.close()

    def test_production_ranker_uses_archive_only_after_live_safety_xp_and_consider(self):
        class FakeHunting:
            def __init__(self, scores=None, excluded=()):
                self.scores = scores or {"an orc thief": 50.0, "a cave rat": 50.0}
                self.excluded = set(excluded)
            def is_excluded_mob(self, name, _state, room_key=None):
                return (name in self.excluded, "fixture exclusion" if name in self.excluded else "safe")
            def score_mob_xp_per_min(self, name, _state):
                return self.scores[name]

        planner = TaskPlanner.__new__(TaskPlanner)
        planner.hunting = FakeHunting()
        planner.persistent_knowledge = self.store
        planner._query_unified = lambda *_a, **_kw: {}
        planner._mob_is_consider_verified = lambda _name: True
        planner._persistent_archive_mob_guidance = (
            lambda name, state: self.store.mob_guidance(name, character_level=state.get("level"))
        )
        state = {"level": 4, "room_key": "100"}
        ranked = planner._rank_in_room_mobs(["an orc thief", "a cave rat"], state)
        self.assertEqual(ranked[0][3], "a cave rat")
        self.assertTrue(ranked[1][5]["advisory_caution"])

        planner.hunting = FakeHunting({"an orc thief": 99.0, "a cave rat": 10.0})
        ranked = planner._rank_in_room_mobs(["an orc thief", "a cave rat"], state)
        self.assertEqual(ranked[0][3], "an orc thief")

        planner.hunting = FakeHunting(excluded={"a cave rat"})
        ranked = planner._rank_in_room_mobs(["an orc thief", "a cave rat"], state)
        self.assertEqual([row[3] for row in ranked], ["an orc thief"])

    def test_planner_ranked_target_flows_through_command_gate_capture_sink(self):
        db = BotDatabase(":memory:")
        sent = []

        async def capture(command):
            sent.append(command)
            return ["captured synthetic response"]

        try:
            gate = CommandGate(db, capture)
            planner = TaskPlanner.__new__(TaskPlanner)
            class FakeHunting:
                def is_excluded_mob(self, name, _state, room_key=None):
                    return (False, "safe")
                def score_mob_xp_per_min(self, name, _state):
                    return 50.0
            planner.hunting = FakeHunting()
            planner.persistent_knowledge = self.store
            planner._query_unified = lambda *_a, **_kw: {}
            planner._mob_is_consider_verified = lambda _name: True
            planner._persistent_archive_mob_guidance = (
                lambda name, state: self.store.mob_guidance(name, character_level=state.get("level"))
            )
            ranked = planner._rank_in_room_mobs(["a cave rat"], {"level": 4, "room_key": "100"})
            selected = ranked[0][3]
            result = asyncio.run(gate.send(f"consider {selected}", respect_cooldown=False))
            self.assertEqual(result.outcome, "ok")
            self.assertEqual(sent, [f"consider {selected}"])
        finally:
            db.close()

    def test_brain_can_read_persistent_knowledge_from_operational_db(self):
        with tempfile.TemporaryDirectory() as tmp:
            same = str(Path(tmp) / "same.db")
            brain = BotBrain(BotConfig(
                db_path=same,
                persistent_knowledge_path=same,
                profiles_path=str(Path(tmp) / "profiles.json"),
            ))
            try:
                self.assertTrue(brain.persistent_knowledge.available)
                self.assertIsNot(brain.persistent_knowledge.conn, brain.db.conn)
                self.assertEqual(
                    brain.persistent_knowledge.conn.execute("PRAGMA query_only").fetchone()[0],
                    1,
                )
                with self.assertRaises(sqlite3.OperationalError):
                    brain.persistent_knowledge.conn.execute(
                        "CREATE TABLE must_not_write_through_knowledge_store(id INTEGER)"
                    )
            finally:
                brain.persistent_knowledge.close()
                brain.db.close()

    def test_brain_defaults_to_same_operational_db_for_read_only_knowledge(self):
        with tempfile.TemporaryDirectory() as tmp:
            same = str(Path(tmp) / "same.db")
            brain = BotBrain(BotConfig(
                db_path=same,
                profiles_path=str(Path(tmp) / "profiles.json"),
            ))
            try:
                self.assertEqual(brain.persistent_knowledge.path, Path(same).resolve())
                self.assertIsNot(brain.persistent_knowledge.conn, brain.db.conn)
                self.assertTrue(brain.persistent_knowledge.available)
            finally:
                brain.persistent_knowledge.close()
                brain.db.close()

    def test_brain_uses_separate_read_only_archive_sidecar(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sidecar_path = root / "archive.db"
            target = sqlite3.connect(sidecar_path)
            target.executescript("""
                CREATE TABLE issue2_ingestion_sources(
                  source_id INTEGER PRIMARY KEY, source_kind TEXT, source_path TEXT,
                  source_sha256 TEXT, source_bytes INTEGER, source_commit TEXT,
                  source_snapshot_sha256 TEXT, captured_at_utc TEXT
                );
                CREATE TABLE issue2_cartobot_records(
                  record_id INTEGER PRIMARY KEY, dataset TEXT, source_table TEXT,
                  source_record_key TEXT, record_sha256 TEXT, area_name TEXT,
                  room_vnum INTEGER, entity_name TEXT, payload_json TEXT
                );
                CREATE TABLE issue2_cartobot_assets(
                  asset_id TEXT PRIMARY KEY, source_id INTEGER, source_path TEXT,
                  source_sha256 TEXT, byte_size INTEGER, media_type TEXT, asset_format TEXT,
                  width INTEGER, height INTEGER, area_slug TEXT, area_name TEXT,
                  room_vnum INTEGER, location_status TEXT, metadata_json TEXT,
                  provenance TEXT, source_commit TEXT, content BLOB
                );
                INSERT INTO issue2_ingestion_sources VALUES
                  (1,'cartobot_snapshot_database','capture.db','hash',100,'fixture','snapshot','now');
                INSERT INTO issue2_cartobot_records VALUES
                  (1,'cartobot_areas','cartobot_areas','area:arravale','sha',
                   'Arravale',NULL,'Arravale','{"area":"Arravale"}');
            """)
            target.commit()
            target.close()
            brain = BotBrain(BotConfig(
                db_path=str(root / "operational.db"),
                persistent_knowledge_path=str(sidecar_path),
                profiles_path=str(root / "profiles.json"),
            ))
            try:
                self.assertTrue(brain.persistent_knowledge.available)
                self.assertIsNot(brain.persistent_knowledge.conn, brain.db.conn)
                self.assertIs(brain.planner.persistent_knowledge, brain.persistent_knowledge)
                self.assertEqual(
                    brain.persistent_knowledge.get_area("Arravale")["payload"]["area"],
                    "Arravale",
                )
                with self.assertRaises(sqlite3.OperationalError):
                    brain.persistent_knowledge.conn.execute(
                        "INSERT INTO issue2_cartobot_records VALUES"
                        "(2,'x','x','x','x',NULL,NULL,NULL,'{}')"
                    )
            finally:
                brain.persistent_knowledge.close()
                brain.db.close()
            self.assertTrue((root / "operational.db").exists())
            self.assertTrue(sidecar_path.exists())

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
