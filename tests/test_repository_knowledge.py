"""Offline repository-ingestion and runtime-retrieval integration tests.

The fixture is synthetic and deliberately labelled as a historical Cartobot archive.
It does not represent a live game session or live-verified world state.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from dod_bot_pkg.db import BotDatabase
from dod_bot_pkg.knowledge_access import KnowledgeRepository
from scripts.build_unified_knowledge_index import create_schema as create_unified_index_schema
from dod_bot_pkg.repository_knowledge import (
    ARCHIVE_REL_DIR,
    _ensure_repository_tables,
    import_cartobot_repository_archive,
    rebuild_search_index,
)


class TestRepositoryKnowledgeIntegration(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.db = BotDatabase(":memory:")
        self.archive = self.root / ARCHIVE_REL_DIR
        (self.archive / "data").mkdir(parents=True)
        (self.archive / "maps" / "visual").mkdir(parents=True)
        (self.archive / "maps" / "screenshots" / "fixture-area").mkdir(parents=True)
        self._write_fixture()
        _ensure_repository_tables(self.db)

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def _write(self, rel: str, text: str):
        path = self.archive / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def _write_fixture(self):
        self._write("README.md", "# Fixture Cartobot capture\nHistorical source fixture.\n")
        self._write("INITIAL_CAPTURE.md", "Captured offline for an integration test.\n")
        self._write("dashboard-statistics.json", json.dumps({
            "source_url": "repository://fixture-cartobot",
            "captured_at": "2026-12-28T00:00:00Z",
            "known_passages": [],
        }))
        self._write("maps/ALL_AREA_MAPS.dot",
                    'digraph "Fixture Area" { 101 [label="#101 Fixture Entrance"]; }\n')
        self._write("maps/fixture-area.dot",
                    'digraph "Fixture Area" { 101 [label="#101 Fixture Entrance"]; 102 [label="#102 Inner Room"]; 101 -> 102 [label="north"]; }\n')
        self._write("maps/visual/fixture-area.svg",
                    '<svg xmlns="http://www.w3.org/2000/svg" width="80" height="40"><text x="2" y="20">Fixture Area</text></svg>\n')
        screenshot = b"\x89PNG\r\n\x1a\nfixture-map-bytes"
        png = self.archive / "maps" / "screenshots" / "fixture-area" / "fixture.png"
        png.write_bytes(screenshot)
        self.screenshot_bytes = screenshot
        self.screenshot_rel = "maps/screenshots/fixture-area/fixture.png"
        self._write("maps/screenshots/manifest.json", json.dumps({
            "screenshots": [{
                "file": "fixture-area/fixture.png",
                "area_slug": "fixture_area",
                "panel": 1,
                "heading": "Fixture Area / floor 0",
                "source_url": "repository://fixture-cartobot/maps/fixture-area",
            }]
        }))
        self._write("data/areas.jsonl", json.dumps({
            "area": "Fixture Area", "vnum_range": "101-102", "rooms": 2,
            "unexplored_exits": 1, "danger_rooms": 1,
            "source_url": "repository://fixture-cartobot/areas",
        }) + "\n")
        self._write("data/vnums.jsonl", json.dumps({
            "vnum": 101, "name": "Fixture Entrance", "area": "Fixture Area",
            "flags": "indoors", "visits": 17, "exits": "north 102",
            "source_url": "repository://fixture-cartobot/vnums/101",
        }) + "\n")
        self._write("data/mobs.jsonl", json.dumps({
            "mob": "a fixture orc", "keyword": "fixture orc", "kill_level": 8,
            "wins": 4, "flees": 1, "deaths": 2, "special": "historical ambush note",
            "source_url": "repository://fixture-cartobot/mobs",
        }) + "\n")
        self._write("data/items.jsonl", json.dumps({
            "item": "fixture sword", "where": "#101 Fixture Entrance, Fixture Area",
            "how": "Dropped by a fixture orc", "price_or_count": "1",
            "identified": "A simple practice blade.",
            "source_url": "repository://fixture-cartobot/items",
        }) + "\n")
        self._write("data/death-rooms.jsonl", json.dumps({
            "vnum": 101, "area": "Fixture Area", "name": "Fixture Entrance",
            "deaths": 2, "source_url": "repository://fixture-cartobot/death-rooms",
        }) + "\n")
        self._write("data/unexplored-exit-rooms.jsonl", json.dumps({
            "vnum": 101, "area": "Fixture Area", "name": "Fixture Entrance",
            "source_url": "repository://fixture-cartobot/unexplored-exits",
        }) + "\n")

    def test_archive_ingestion_search_assets_and_room_telemetry(self):
        result = import_cartobot_repository_archive(self.db, root_dir=self.root)
        self.assertEqual(result["status"], "imported")
        self.assertEqual(result["records"]["areas"], 1)
        self.assertEqual(result["records"]["rooms"], 1)
        self.assertEqual(result["records"]["mobs"], 1)
        self.assertEqual(result["records"]["items"], 1)
        self.assertGreaterEqual(result["map_assets"], 3)

        repo = KnowledgeRepository(self.db)
        assets = repo.list_map_assets(area_slug="fixture_area", include_content=True)
        screenshot = next(a for a in assets if a["asset_type"] == "screenshot")
        self.assertEqual(screenshot["content"], self.screenshot_bytes)
        self.assertEqual(screenshot["content_sha256"], __import__("hashlib").sha256(self.screenshot_bytes).hexdigest())
        self.assertEqual(screenshot["byte_size"], len(self.screenshot_bytes))

        item_sources = repo.get_item_sources("fixture sword")
        self.assertEqual(len(item_sources), 1)
        self.assertEqual(item_sources[0]["seller_category"], "mob_dropped")
        self.assertFalse(item_sources[0]["equip_eligible"])
        self.assertEqual(
            repo.get_item_sources("fixture sword", seller_category="mob_dropped")[0]["item_name"],
            "fixture sword",
        )

        telemetry = repo.get_room_telemetry(vnums={101})
        self.assertTrue(telemetry[101]["archive_death_room"])
        self.assertTrue(telemetry[101]["archive_unexplored_exit_room"])
        self.assertEqual(telemetry[101]["archive_visit_count"], 17)
        self.assertEqual(telemetry[101]["archive_name"], "Fixture Entrance")
        self.assertEqual(telemetry[101]["archive_area"], "Fixture Area")
        self.assertEqual(telemetry[101]["archive_exits"], "north 102")
        self.assertEqual(telemetry[101]["verification_status"], "historical_unverified_not_live_room_state")
        self.assertEqual(telemetry[101]["provenance"], "cartobot_repository_snapshot")

        fallback_exits = repo.get_exit_observations(from_vnum=101, direction="north")
        self.assertEqual(len(fallback_exits), 1)
        self.assertEqual(fallback_exits[0]["to_vnum"], 102)
        self.assertEqual(fallback_exits[0]["raw_token"], "north 102")
        self.assertFalse(fallback_exits[0]["is_live_verified"])

        self.db.conn.execute("""
            CREATE TABLE cartobot_repository_exit_observations(
              snapshot_id TEXT,source_exit_id INTEGER,from_vnum INTEGER,direction TEXT,
              to_vnum INTEGER,is_locked INTEGER,is_incomplete INTEGER,raw_token TEXT,
              conflict_status TEXT,local_verified INTEGER,last_verified_ts TEXT,
              PRIMARY KEY(snapshot_id,source_exit_id)
            )
        """)
        self.db.conn.execute(
            "INSERT INTO cartobot_repository_exit_observations VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            ("fixture-snapshot", 1, 101, "north", 102, 0, 0, "north->102",
             "unverified", 0, None),
        )
        exits = repo.get_exit_observations(from_vnum=101, direction="north")
        self.assertEqual(len(exits), 1)
        self.assertEqual(exits[0]["to_vnum"], 102)
        self.assertFalse(exits[0]["is_live_verified"])
        self.assertEqual(
            exits[0]["verification_status"],
            "historical_unverified_not_route_authority",
        )
        self.db.conn.commit()

        # The Cartobot source remains separate from locally observed rooms/exits.
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM rooms").fetchone()[0], 0)
        self.assertGreater(self.db.conn.execute("SELECT COUNT(*) FROM cartobot_rooms").fetchone()[0], 0)

        domain = rebuild_search_index(self.db)
        self.assertGreater(domain["search_documents"], 0)
        mob = repo.search("fixture orc", domain="historical_mobs", limit=5)
        self.assertTrue(mob)
        self.assertEqual(mob[0]["source_table"], "cartobot_mobs")
        self.assertEqual(mob[0]["verification_status"], "unverified")
        area = repo.search("fixture area", domain="world_topology", limit=5)
        self.assertTrue(area)
        self.assertEqual(area[0]["verification_status"], "unverified")

        context = repo.decision_context(area="Fixture Area", target_mob="fixture orc", level=5)
        self.assertTrue(context["area"])
        self.assertTrue(context["target_mob"])
        self.assertEqual(context["target_mob"][0]["provenance"], "cartobot_historical_archive")
        # This archived kill-level is higher than the test character's level. It must
        # remain visible so the planner can apply a conservative historical caution.
        self.assertEqual(context["target_mob"][0]["min_level"], 8)

    def test_historical_dashboard_is_exposed_without_becoming_current_player_state(self):
        import_cartobot_repository_archive(self.db, root_dir=self.root)
        historical = {
            "historical_player_snapshot": {
                "kills": 33123, "deaths": 76, "rooms_mapped": 2587,
                "note": "Earlier snapshot; not current player state.",
            },
            "world_statistics": {
                "map_marked_death_rooms": 1336,
                "total_room_visits": 1687213,
                "mob_wins": 20098,
            },
            "excluded": ["character skill names and learned percentages"],
        }
        self.db.set_kv("cartobot_repository_dashboard", historical)
        rebuild_search_index(self.db)
        status = KnowledgeRepository(self.db).get_status()
        self.assertTrue(status["dashboard_available"])
        self.assertEqual(status["dashboard_summary"], historical)
        self.assertEqual(
            status["dashboard_verification_status"],
            "historical_snapshot_not_current_player_state",
        )
        self.assertTrue(status["archive_imported"])
        self.assertGreater(status["domain_search_documents"], 0)

    def test_repeat_ingestion_is_idempotent_and_preserves_asset_hashes(self):
        first = import_cartobot_repository_archive(self.db, root_dir=self.root)
        first_counts = {
            table: self.db.conn.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0]
            for table in (
                "cartobot_repository_sources", "cartobot_repository_records",
                "cartobot_repository_map_assets", "cartobot_rooms",
                "cartobot_mobs", "cartobot_items",
            )
        }
        first_hashes = [
            tuple(row) for row in self.db.conn.execute(
                "SELECT asset_path,content_sha256,byte_size FROM cartobot_repository_map_assets ORDER BY asset_path"
            )
        ]
        second = import_cartobot_repository_archive(self.db, root_dir=self.root)
        second_counts = {
            table: self.db.conn.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0]
            for table in first_counts
        }
        second_hashes = [
            tuple(row) for row in self.db.conn.execute(
                "SELECT asset_path,content_sha256,byte_size FROM cartobot_repository_map_assets ORDER BY asset_path"
            )
        ]
        self.assertEqual(first["status"], "imported")
        self.assertEqual(second["status"], "unchanged")
        self.assertEqual(first_counts, second_counts)
        self.assertEqual(first_hashes, second_hashes)

    def test_generic_repository_binary_assets_are_hash_verified_and_retrievable(self):
        create_unified_index_schema(self.db.conn)
        raw = b"\x89PNG\r\n\x1a\nrepo-asset-bytes"
        sha = hashlib.sha256(raw).hexdigest()
        self.db.conn.execute(
            "INSERT INTO botbrain_repository_blobs VALUES(?,?,?,?,?)",
            (sha, len(raw), sqlite3.Binary(raw), "image/png", "maps/test.png"),
        )
        self.db.conn.execute(
            "INSERT INTO botbrain_repository_files(source_path,git_commit,git_blob_sha,"
            "content_sha256,byte_size,mime_type,category,disposition,disposition_reason,"
            "line_count,indexed_chunks,blob_sha256,indexed_at_utc) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
            ("maps/test.png","commit123","gitblob123",sha,len(raw),"image/png",
             "gameplay_visual_or_map_asset","indexed_binary_asset","exact bytes retained",
             None,1,sha,"2026-12-30T00:00:00Z"),
        )
        self.db.conn.execute(
            "INSERT INTO botbrain_repository_files(source_path,git_commit,git_blob_sha,"
            "content_sha256,byte_size,mime_type,category,disposition,disposition_reason,"
            "line_count,indexed_chunks,blob_sha256,indexed_at_utc) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
            ("private/dod_local_credentials.json","commit123","gitblob456",
             hashlib.sha256(b"excluded").hexdigest(),8,"application/json",
             "excluded_sensitive","excluded","credential path",None,0,None,
             "2026-12-30T00:00:00Z"),
        )
        repo = KnowledgeRepository(self.db)
        asset = repo.get_repository_file_bytes("maps/test.png")
        self.assertEqual(asset["content"], raw)
        self.assertEqual(asset["content_sha256"], sha)
        self.assertEqual(asset["git_commit"], "commit123")
        self.assertIsNone(repo.get_repository_file_bytes("private/dod_local_credentials.json"))
        listed = repo.list_repository_files(category="gameplay_visual_or_map_asset")
        self.assertEqual(listed[0]["source_path"], "maps/test.png")

    def test_embedded_database_asset_is_hash_verified_and_retrievable(self):
        create_unified_index_schema(self.db.conn)
        payload = b"\x89PNG\r\n\x1a\nembedded-database-map"
        sha = hashlib.sha256(payload).hexdigest()
        self.db.conn.execute(
            "INSERT INTO botbrain_knowledge_binary_assets("
            "source_table,source_key,source_column,content_sha256,byte_size,media_type,"
            "content,evidence_class,indexed_at_utc) VALUES(?,?,?,?,?,?,?,?,?)",
            ("issue2_cartobot_assets","asset_id=map-1","content",sha,len(payload),
             "image/png",sqlite3.Binary(payload),"gameplay_knowledge_candidate",
             "2026-12-30T00:00:00Z"),
        )
        repo = KnowledgeRepository(self.db)
        row = repo.get_database_binary_asset_bytes(
            "issue2_cartobot_assets","asset_id=map-1","content"
        )
        self.assertEqual(row["content"], payload)
        self.assertEqual(row["content_sha256"], sha)
        self.assertEqual(row["media_type"], "image/png")
        listed = repo.list_database_binary_assets(
            source_table="issue2_cartobot_assets"
        )
        self.assertEqual(listed[0]["byte_size"], len(payload))

    def test_readonly_query_template_rejects_mutations(self):
        self.db.conn.execute(
            "INSERT INTO squishums_query_templates(query_key,description,sql_text) "
            "VALUES('fixture_rooms','Fixture read-only query',"
            "'SELECT :vnum AS vnum')"
        )
        self.db.conn.execute(
            "INSERT INTO squishums_query_templates(query_key,description,sql_text) "
            "VALUES('fixture_delete','Must be rejected','DELETE FROM cartobot_rooms')"
        )
        repo = KnowledgeRepository(self.db)
        good = repo.run_template("fixture_rooms", {"vnum": 101})
        bad = repo.run_template("fixture_delete")
        self.assertEqual(good[0]["vnum"], 101)
        self.assertEqual(bad, [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
