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
from dod_bot_pkg.skills import SkillsManager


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
        CREATE TABLE skills(class TEXT,type TEXT,level TEXT,name TEXT,adept_pct TEXT,min_pos TEXT,required_style TEXT,updated_at TEXT);
        INSERT INTO skills VALUES('Mage','Spell','10','fireball','95',NULL,NULL,'2026-12-29');
        CREATE TABLE slist_skill_source_evidence(
            source_path TEXT,source_sha256 TEXT,class_name TEXT,skill_type TEXT,
            skill_level INTEGER,skill_name TEXT,adept_pct INTEGER,source_line_start INTEGER,
            source_line_end INTEGER,raw_text TEXT,evidence_class TEXT,captured_at TEXT
        );
        INSERT INTO slist_skill_source_evidence VALUES(
            '2026-12-20#23-05-18.txt',
            '20e24ff12a9c15584d2ce19cd7e51ec1c0a825536d549b4c8e7fd9349dc7fa91',
            'Mage','Spell',10,'fireball',95,100,100,'fireball (95%)',
            'historical_slist_capture','2026-12-20T23:05:18'
        );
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

    def test_repository_index_status_does_not_claim_unreconciled_files_are_accounted(self):
        self.conn.execute("""
            CREATE TABLE botbrain_repository_index_state(
                singleton INTEGER PRIMARY KEY, tracked_files INTEGER,
                indexed_text_files INTEGER, indexed_binary_files INTEGER,
                excluded_files INTEGER, text_chunks INTEGER, archive_entries INTEGER,
                git_commit TEXT, indexed_at_utc TEXT
            )
        """)
        self.conn.execute(
            "INSERT INTO botbrain_repository_index_state VALUES(1,444,200,10,5,2500,30,'oldcommit','2026-12-30T00:00:00Z')"
        )
        status = self.store.knowledge_index_status()
        self.assertEqual(status["repository_tracked_files"], 444)
        self.assertIsNone(status["repository_unaccounted_files"])
        self.assertEqual(status["repository_accounting_status"], "manifest_only_not_reconciled")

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


    def test_historical_class_slist_is_exposed_as_non_executable_catalogue(self):
        rows = self.store.get_class_skills("Mage", max_level=10)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["name"], "fireball")
        self.assertTrue(rows[0]["catalogue_only"])
        self.assertIsNone(rows[0]["min_pos"])
        self.assertIsNone(rows[0]["required_style"])
        self.assertFalse(rows[0]["executable"])
        self.assertEqual(rows[0]["verification_status"], "historical_not_live_verified")
        self.assertEqual(rows[0]["source_path"], "2026-12-20#23-05-18.txt")
        self.assertEqual(
            rows[0]["source_sha256"],
            "20e24ff12a9c15584d2ce19cd7e51ec1c0a825536d549b4c8e7fd9349dc7fa91",
        )
        self.assertEqual(rows[0]["source_line_start"], 100)
        self.assertEqual(rows[0]["source_line_end"], 100)
        self.assertEqual(rows[0]["source_raw_text"], "fireball (95%)")

    def test_skill_manager_uses_sidecar_catalogue_but_requires_live_character_slist(self):
        class FakeDB:
            def __init__(self):
                self.character_rows = []

            def get_character_state(self):
                return {"char_name": "Test", "class_name": "Mage", "level": 10}

            def get_unlocked_skills(self, class_name, level):
                return []

            def get_character_skills(self, char_name, class_name):
                return list(self.character_rows)

            def get_kv(self, key, default=None):
                return default

        db = FakeDB()
        manager = SkillsManager(
            db=db, gate=object(), survival=object(), persistent_knowledge=self.store
        )
        rows = manager.get_unlocked_skills_for_character()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["name"], "fireball")
        self.assertTrue(rows[0]["catalogue_only"])
        self.assertFalse(rows[0]["usable"])
        self.assertFalse(rows[0]["needs_training"])
        self.assertEqual(rows[0]["source_path"], "2026-12-20#23-05-18.txt")
        self.assertEqual(rows[0]["source_line_start"], 100)

        db.character_rows = [{
            "skill_name": "fireball", "skill_type": "Spell", "unlocked_level": 10,
            "current_pct": 0, "adept_pct": 95, "min_pos": "standing",
            "required_style": "fighting", "trainer_capped": False, "trainer_cap_pct": None,
            "practice_verified": True, "practice_failed_reason": None,
            "deferred_until_utc": None,
        }]
        live_rows = manager.get_unlocked_skills_for_character()
        self.assertEqual(len(live_rows), 1)
        self.assertFalse(live_rows[0]["catalogue_only"])
        self.assertFalse(live_rows[0]["usable"])
        self.assertEqual(live_rows[0]["min_pos"], "standing")
        self.assertEqual(live_rows[0]["required_style"], "fighting")
        self.assertTrue(live_rows[0]["needs_training"])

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

    def test_mob_guidance_merges_operational_danger_encounters_and_death_history(self):
        self.conn.executescript("""
            CREATE TABLE mob_danger_stats(
              mob_name TEXT PRIMARY KEY,danger_score REAL,max_burst INTEGER,avg_dpr REAL,
              special_attacks_json TEXT,deaths INTEGER,flees INTEGER,victories INTEGER,
              is_boss INTEGER,notes TEXT,updated_at TEXT
            );
            INSERT INTO mob_danger_stats VALUES
              ('orc thief',17.03,2,0.83,'["lunges","nicks"]',1,2,6,0,'measured danger notes','now');
            CREATE TABLE mobs(
              name TEXT PRIMARY KEY,aggro INTEGER,consider_text TEXT,mob_alignment TEXT,
              first_seen TEXT,last_seen TEXT,mob_level INTEGER,equipment_inspected INTEGER,
              kill_level INTEGER,mauled_count INTEGER,wins_count INTEGER,flees_count INTEGER,
              deaths_count INTEGER
            );
            INSERT INTO mobs VALUES
              ('an orc thief',1,'easy',NULL,NULL,NULL,12,0,15,1,6,2,1);
            CREATE TABLE mob_encounters(
              id INTEGER PRIMARY KEY,mob_name TEXT,norm_mob_name TEXT,outcome TEXT,
              measurement_confidence TEXT,clean_damage_taken INTEGER,clean_max_burst INTEGER,
              damage_taken INTEGER,max_burst INTEGER,area TEXT,room_vnum INTEGER,
              observation_source TEXT
            );
            INSERT INTO mob_encounters VALUES
              (1,'orc thief','orc thief','victory','clean',2,2,2,2,'Hobgoblin Keep',1604,'live'),
              (2,'orc thief','orc thief','interrupted','confounded',NULL,NULL,0,0,'Hobgoblin Keep',1604,'live');
            CREATE TABLE death_analyses(
              id INTEGER PRIMARY KEY,mob_name TEXT,ts TEXT,level INTEGER,area TEXT,
              room_vnum INTEGER,primary_cause TEXT,evidence_json TEXT,recommendations_json TEXT
            );
            INSERT INTO death_analyses VALUES
              (1,'orc thief','2026-12-01',5,'Hobgoblin Keep',1604,'outnumbered_adds','{}','[]');
            CREATE TABLE kill_history(
              id INTEGER PRIMARY KEY,mob_name TEXT,ts TEXT,room_vnum INTEGER,area TEXT,
              xp_gained INTEGER,time_to_kill_sec REAL,damage_taken INTEGER
            );
            INSERT INTO kill_history VALUES
              (1,'orc thief','2026-12-01',1604,'Hobgoblin Keep',10,8.5,2);
            CREATE TABLE mob_spawns(
              mob_name TEXT,room_key TEXT,room_vnum INTEGER,area TEXT,seen_count INTEGER,
              state TEXT,confidence REAL
            );
            INSERT INTO mob_spawns VALUES
              ('orc thief','1604::Courtyard::Hobgoblin Keep',1604,'Hobgoblin Keep',10,'observed_in_room',0.9);
            CREATE TABLE mob_respawns(
              mob_name TEXT,room_key TEXT,area TEXT,avg_respawn_sec REAL,min_respawn_sec REAL,
              max_respawn_sec REAL,samples INTEGER
            );
            INSERT INTO mob_respawns VALUES
              ('orc thief','1604::Courtyard::Hobgoblin Keep','Hobgoblin Keep',120,100,140,3);
        """)
        guidance = self.store.mob_guidance("an orc thief", character_level=4)
        self.assertTrue(guidance["matched"])
        self.assertTrue(guidance["advisory_caution"])
        # This sidecar has no active character identity; unscoped legacy
        # combat/death observations must not be treated as personal evidence.
        self.assertEqual(guidance["operational_observations"]["encounter_count"], 0)
        self.assertEqual(guidance["operational_observations"]["clean_encounter_metrics"]["sample_count"], 0)
        self.assertEqual(guidance["operational_observations"]["death_analysis_count"], 0)
        self.assertEqual(guidance["operational_observations"]["spawn_locations"][0]["room_vnum"], 1604)
        self.assertEqual(guidance["operational_observations"]["respawn_observations"][0]["samples"], 3)
        self.assertEqual(
            guidance["policy"],
            "secondary_planner_tiebreak_only_never_autonomous_exclusion",
        )

    def test_personal_mob_guidance_is_scoped_to_active_character_and_class(self):
        db = BotDatabase(":memory:")
        try:
            db.update_character_vitals(char_name="Kael", class_name="Warrior", level=30)
            db.record_mob_encounter(
                mob_name="orc thief", outcome="death", player_level=30,
                max_burst=55, avg_dpr=25.0, special_attacks=["backstab"],
            )
            db.record_kill("orc thief", None, None, "Hobgoblin Keep", xp_gained=500)
            store = PersistentKnowledgeStore(db)
            warrior = store.mob_guidance("orc thief", character_level=30)
            self.assertEqual(warrior["operational_observations"]["encounter_count"], 1)
            self.assertEqual(warrior["operational_observations"]["kill_history_count"], 1)

            db.update_character_vitals(class_name="Ranger", level=1)
            ranger = store.mob_guidance("orc thief", character_level=1)
            self.assertEqual(ranger["operational_observations"]["encounter_count"], 0)
            self.assertEqual(ranger["operational_observations"]["kill_history_count"], 0)
        finally:
            db.close()

    def test_full_text_search_preserves_database_and_repository_provenance(self):
        self.conn.executescript("""
            CREATE VIRTUAL TABLE botbrain_knowledge_fts USING fts5(
              source_table UNINDEXED,source_key UNINDEXED,evidence_class UNINDEXED,content
            );
            INSERT INTO botbrain_knowledge_fts VALUES
              ('help_topics','keyword=FIREBALL','captured_game_help',
               'FIREBALL: a mage spell that launches a fiery projectile');
            CREATE VIRTUAL TABLE botbrain_repository_fts USING fts5(
              source_path UNINDEXED,category UNINDEXED,archive_entry UNINDEXED,
              line_start UNINDEXED,line_end UNINDEXED,content
            );
            INSERT INTO botbrain_repository_fts VALUES
              ('knowledge/world.jsonl','captured_gameplay_knowledge','', '1','1',
               'fireball mage spell source capture'),
              ('@gitref/old/cartobot-src (1).zip','archive_member_reference','cartobot/dodbot.py','1','1',
               'supersededcartobotmarker'),
              ('@gitref/old/cartobot/dodbot.py','repository_text','','1','1',
               'supersededcartobotmarker'),
              ('@gitref/old/cartobot/README.md','gameplay_reference_or_project_document','','1','1',
               'supersededcartobotmarker'),
              ('@gitref/old/public/assets/aistudio/cartobot_source_bundle_1__4dd07eea.txt',
               'repository_text','','1','1','supersededcartobotmarker'),
              ('@gitref/current/cartobot-src (3).zip','archive_member_reference','cartobot/dodbot.py','1','1',
               'currentcartobotmarker'),
              ('@gitref/current/cartobot/dodbot.py','repository_text','','1','1',
               'currentcartobotmarker');
            CREATE TABLE botbrain_repository_files(
              source_path TEXT,content_sha256 TEXT
            );
            INSERT INTO botbrain_repository_files VALUES
              ('@gitref/old/cartobot/dodbot.py',
               '5cee6256790f1c6bca523c2c66a3fa8f6d7999e9092e7cb74213af8ec54bd087'),
              ('@gitref/old/cartobot/README.md',
               'c82fd780567fa3d056631dca55cb07fcf6a6fc3dc1d04baa360c43b0f33f57b4'),
              ('@gitref/current/cartobot/dodbot.py',
               '55c33865c5026f8f42b7eb7bce53c82b1318ce0746c2399e4795c69e64567a05');
        """)
        db_hits = self.store.search_all_knowledge("fireball mage", limit=5)
        self.assertTrue(db_hits)
        self.assertEqual(db_hits[0]["source_table"], "help_topics")
        self.assertEqual(db_hits[0]["verification_status"], "preserve_source_status_do_not_promote")
        repo_hits = self.store.search_repository_sources("fireball", limit=5)
        self.assertTrue(repo_hits)
        self.assertEqual(repo_hits[0]["source_path"], "knowledge/world.jsonl")
        self.assertEqual(repo_hits[0]["verification_status"], "reference_only_requires_domain_validation")
        stale_hits = self.store.search_repository_sources(
            "supersededcartobotmarker", limit=20, include_engineering=True
        )
        self.assertEqual(stale_hits, [])
        historical_hits = self.store.search_repository_sources(
            "supersededcartobotmarker", limit=20,
            include_engineering=True, include_superseded_cartobot=True,
        )
        self.assertEqual(len(historical_hits), 4)
        self.assertTrue(all(hit["superseded"] for hit in historical_hits))
        current_hits = self.store.search_repository_sources(
            "currentcartobotmarker", limit=20, include_engineering=True
        )
        self.assertEqual(len(current_hits), 2)
        self.assertTrue(all(not hit["superseded"] for hit in current_hits))

    def test_operational_database_without_cartobot_tables_is_safe_and_searchable(self):
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.execute("CREATE TABLE help_topics(primary_keyword TEXT,body_plain TEXT,min_level INTEGER,aliases_json TEXT,captured_at TEXT)")
        conn.execute("INSERT INTO help_topics VALUES('FIREBALL','mage fire spell',1,'[]','now')")
        store = PersistentKnowledgeStore(conn)
        try:
            self.assertTrue(store.available)
            self.assertEqual(store.search_areas("Town"), [])
            self.assertEqual(store.search_mobs("orc"), [])
            self.assertEqual(store.search_repository_sources("fireball"), [])
            self.assertFalse(store.find_route(100, 101)["found"])
            context = store.decision_context(area="Town", target_mob="orc thief")
            self.assertEqual(context["area"], None)
            self.assertEqual(context["target_mobs"], [])
            self.assertEqual(context["knowledge_index_status"]["database_full_text_available"], False)
        finally:
            conn.close()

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
                CREATE TABLE bot_kv(key TEXT PRIMARY KEY, value TEXT, updated_at TEXT);
                INSERT INTO bot_kv VALUES
                  ('cartobot_repository_dashboard','{"areas":46,"rooms":2587}','now');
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
                self.assertIs(brain.skills.persistent_knowledge, brain.persistent_knowledge)
                self.assertIs(brain.knowledge_repo.conn, brain.persistent_knowledge.conn)
                self.assertIs(brain.bosses.persistent_knowledge, brain.persistent_knowledge)
                self.assertIs(brain.combat.persistent_knowledge, brain.persistent_knowledge)
                self.assertIs(brain.hunting.persistent_knowledge, brain.persistent_knowledge)
                self.assertIs(brain.equipment.persistent_knowledge, brain.persistent_knowledge)
                self.assertIs(brain.mapper.persistent_knowledge, brain.persistent_knowledge)
                self.assertEqual(
                    brain.knowledge_repo.get_historical_dashboard(),
                    {"areas": 46, "rooms": 2587},
                )
                readiness = brain.inspect_persistent_knowledge()
                self.assertTrue(any(
                    item.startswith("cartobot_areas:")
                    for item in readiness["repository_missing"]
                ))
                self.assertFalse(any(
                    item.startswith(("cartobot_areas:", "cartobot_rooms:", "cartobot_exits:",
                                     "cartobot_mobs:", "cartobot_items:", "map_svg:", "map_dot:",
                                     "screenshot:", "cartobot_repository_records:",
                                     "squishums_search_documents:", "squishums_query_templates:"))
                    for item in readiness["missing"]
                ))
                self.assertTrue(any(
                    item.startswith("repository_cartobot_areas:")
                    for item in readiness["missing"]
                ))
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

    def test_repository_historical_mob_prior_is_advisory_tiebreak_only(self):
        planner = TaskPlanner.__new__(TaskPlanner)
        class FakeStore:
            def mob_guidance(self, mob_name, *, character_level=None):
                return {"matched":True,"advisory_caution":False,"mob_name":mob_name,
                        "policy":"secondary_planner_tiebreak_only_never_autonomous_exclusion"}
        class FakeRepository:
            def get_mob_prior(self, mob_name):
                return {"mob_name":mob_name,"kill_level":12,"wins":1,"flees":0,"deaths":4,
                        "provenance":"cartobot_historical_archive","verification_status":"unverified"}
        planner.persistent_knowledge = FakeStore()
        planner.knowledge_repo = FakeRepository()
        result = planner._persistent_archive_mob_guidance("an orc thief", {"level": 4})
        self.assertTrue(result["advisory_caution"])
        self.assertTrue(result["repository_historical_prior"]["advisory_caution"])
        self.assertTrue(result["repository_historical_prior"]["under_kill_level_estimate"])
        self.assertEqual(result["repository_historical_prior"]["policy"],
                         "historical_tie_break_only_never_live_safety_authority")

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
