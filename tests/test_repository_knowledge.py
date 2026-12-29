"""Tests for durable, offline repository-knowledge assimilation."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from dod_bot_pkg.db import BotDatabase
from dod_bot_pkg.repository_knowledge import (
    LEDGER_KEY,
    get_repository_knowledge_status,
    get_repository_mob_prior,
    get_repository_room_telemetry,
    import_cartobot_repository_archive,
)


class RepositoryKnowledgeTests(unittest.TestCase):
    def _fixture(self, root: Path) -> None:
        base = root / "knowledge/cartobot/site-capture/2026-12-28"
        for rel in (
            "data/areas.jsonl",
            "data/vnums.jsonl",
            "data/mobs.jsonl",
            "data/items.jsonl",
            "data/death-rooms.jsonl",
            "data/unexplored-exit-rooms.jsonl",
            "maps/screenshots/manifest.json",
            "dashboard-statistics.json",
            "maps/visual",
            "maps/screenshots/test-area",
            "maps",
        ):
            p = base / rel
            if p.suffix:
                p.parent.mkdir(parents=True, exist_ok=True)
            else:
                p.mkdir(parents=True, exist_ok=True)

        (base / "data/areas.jsonl").write_text(
            json.dumps({"area":"Test Area","vnum_range":"100-101","rooms":2,
                        "unexplored_exits":1,"danger_rooms":1,"source_url":"fixture://areas"})+"\n",
            encoding="utf-8")
        (base / "data/vnums.jsonl").write_text(
            json.dumps({"vnum":100,"name":"Test Room","area":"Test Area",
                        "exits":"north→#101","flags":"danger","visits":17,
                        "death_room":True,"unexplored_exit_room":False,
                        "source_url":"fixture://rooms"})+"\n",
            encoding="utf-8")
        (base / "data/mobs.jsonl").write_text(
            json.dumps({"mob":"A test goblin is here.","keyword":"goblin",
                        "kill_level":"12","wins":8,"flees":2,"deaths":1,
                        "special":"never attack","source_url":"fixture://mobs"})+"\n",
            encoding="utf-8")
        (base / "data/items.jsonl").write_text(
            json.dumps({"item":"a test sword","how":"dropped by","where":"#100 Test Room, Test Area",
                        "price_or_count":None,"identified":"damage: 3",
                        "source_url":"fixture://items"})+"\n",
            encoding="utf-8")
        (base / "data/death-rooms.jsonl").write_text(
            json.dumps({"vnum":100,"name":"Test Room","area":"Test Area",
                        "source_url":"fixture://map","marker_class":"r danger"})+"\n",
            encoding="utf-8")
        (base / "data/unexplored-exit-rooms.jsonl").write_text(
            json.dumps({"vnum":100,"name":"Test Room","area":"Test Area"})+"\n",
            encoding="utf-8")
        (base / "dashboard-statistics.json").write_text(
            json.dumps({"source_url":"fixture://dashboard","captured_at":"2026-12-28",
                        "historical_player_snapshot":{"level":84,"kills":33123,"deaths":76},
                        "world_statistics":{"rooms":1}}),
            encoding="utf-8")
        manifest = {"areas":[{"area_slug":"test-area","source_url":"fixture://map",
                    "screenshots":[{"file":"knowledge/cartobot/site-capture/2026-12-28/maps/screenshots/test-area/test.png",
                                    "panel":1,"heading":"Test floor"}]}]}
        (base / "maps/screenshots/manifest.json").write_text(json.dumps(manifest),encoding="utf-8")
        (base / "maps/screenshots/test-area/test.png").write_bytes(b"fake-png-bytes")
        (base / "maps/test-area.dot").write_text(
            '"100" [label="Test Room"];\n"101" [label="Other Room"];\n"100" -> "101" [label="north"];\n',
            encoding="utf-8")
        (base / "maps/visual/test-area.svg").write_text(
            '<svg xmlns="http://www.w3.org/2000/svg"></svg>',encoding="utf-8")

    def test_import_is_idempotent_and_persists_records_and_assets(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._fixture(root)
            db = BotDatabase(root / "brain.sqlite")
            try:
                first = import_cartobot_repository_archive(db, root_dir=root)
                second = import_cartobot_repository_archive(db, root_dir=root)
                self.assertEqual(first["status"], "imported")
                self.assertEqual(second["status"], "unchanged")
                self.assertEqual(first["records"]["rooms"], 1)
                self.assertEqual(first["records"]["mobs"], 1)
                self.assertEqual(first["records"]["items"], 1)
                self.assertEqual(db.conn.execute(
                    "SELECT visits FROM cartobot_rooms WHERE vnum=100").fetchone()[0], 17)
                self.assertEqual(db.conn.execute(
                    "SELECT wins FROM cartobot_mobs WHERE mob_key LIKE 'repo-mob:%'").fetchone()[0], 8)
                self.assertEqual(db.conn.execute(
                    "SELECT COUNT(*) FROM cartobot_repository_records WHERE dataset='death_rooms'").fetchone()[0], 1)
                telemetry = get_repository_room_telemetry(db, vnums={100})
                self.assertTrue(telemetry[100]["archive_death_room"])
                self.assertEqual(telemetry[100]["archive_visit_count"], 17)
                self.assertEqual(telemetry[100]["archive_source_flags"], "danger")
                prior = get_repository_mob_prior(db, "goblin")
                self.assertIsNotNone(prior)
                self.assertEqual(prior["kill_level"], 12)
                self.assertFalse(prior["is_live_verified"])
                db.conn.execute(
                    """
                    INSERT INTO cartobot_mobs
                        (mob_key, mob_line, keyword, kill_level, wins, flees, deaths,
                         notes, guessed_areas_json, snapshot_id, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        "repo-mob:cave-goblin",
                        "A cave goblin is here.",
                        "goblin",
                        14,
                        2,
                        0,
                        0,
                        "second variant",
                        "[]",
                        "fixture-snapshot",
                        "2026-12-28T00:00:00Z",
                    ),
                )
                db.conn.commit()
                self.assertIsNone(get_repository_mob_prior(db, "goblin"))
                self.assertEqual(
                    get_repository_mob_prior(db, "cave goblin")["kill_level"], 14
                )
                self.assertIsNone(get_repository_mob_prior(db, "unrelated dragon"))
                catalogue_item = db.conn.execute(
                    "SELECT needs_review, source FROM items WHERE name='a test sword'"
                ).fetchone()
                self.assertIsNotNone(catalogue_item)
                self.assertEqual(catalogue_item["needs_review"], 1)
                self.assertEqual(catalogue_item["source"], "cartobot_repository_archive")
                asset = db.conn.execute(
                    "SELECT content, asset_type FROM cartobot_repository_map_assets WHERE asset_type='screenshot'"
                ).fetchone()
                self.assertEqual(bytes(asset["content"]), b"fake-png-bytes")
                self.assertEqual(asset["asset_type"], "screenshot")
                self.assertEqual(get_repository_knowledge_status(db)["status"], "ready")
                self.assertEqual(db.get_kv("cartobot_repository_dashboard")["historical_player_snapshot"]["deaths"], 76)
            finally:
                db.close()

    def test_archive_does_not_downgrade_existing_identified_item(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._fixture(root)
            db = BotDatabase(root / "brain.sqlite")
            try:
                db.upsert_item(
                    name="a test sword",
                    keywords="test sword",
                    item_type="weapon",
                    raw_identify_text="Verified local identify output",
                    needs_review=False,
                )
                import_cartobot_repository_archive(db, root_dir=root)
                rows = db.conn.execute(
                    "SELECT needs_review, raw_identify_text FROM items WHERE LOWER(name)=LOWER(?)",
                    ("a test sword",),
                ).fetchall()
                self.assertEqual(len(rows), 1)
                self.assertEqual(rows[0]["needs_review"], 0)
                self.assertEqual(rows[0]["raw_identify_text"], "Verified local identify output")
            finally:
                db.close()

    def test_full_checked_in_archive_is_retained_offline(self) -> None:
        root = Path(__file__).resolve().parents[1]
        db = BotDatabase(":memory:")
        try:
            result = import_cartobot_repository_archive(db, root_dir=root)
            self.assertEqual(result["status"], "imported")
            expected = {
                "areas": 46,
                "rooms": 2587,
                "mobs": 1243,
                "items": 737,
                "death_rooms": 1336,
                "unexplored_exit_rooms": 42,
            }
            self.assertEqual(result["records"], expected)
            self.assertEqual(db.conn.execute(
                "SELECT COUNT(*) FROM cartobot_repository_map_assets WHERE asset_type='screenshot'"
            ).fetchone()[0], 124)
            self.assertEqual(db.conn.execute(
                "SELECT COUNT(*) FROM cartobot_repository_map_assets WHERE asset_type='map_svg'"
            ).fetchone()[0], 46)
            self.assertEqual(db.conn.execute(
                "SELECT COUNT(*) FROM cartobot_repository_records WHERE dataset='rooms'"
            ).fetchone()[0], 2587)
            dashboard = db.get_kv("cartobot_repository_dashboard")
            self.assertEqual(dashboard["historical_player_snapshot"]["kills"], 33123)
            self.assertEqual(dashboard["historical_player_snapshot"]["deaths"], 76)
            self.assertEqual(import_cartobot_repository_archive(db, root_dir=root)["status"], "unchanged")
        finally:
            db.close()

    def test_missing_archive_does_not_claim_success(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = BotDatabase(Path(tmp) / "brain.sqlite")
            try:
                result = import_cartobot_repository_archive(db, root_dir=tmp)
                self.assertEqual(result["status"], "unavailable")
                self.assertEqual(get_repository_knowledge_status(db)["status"], "not_imported")
                db.set_kv(LEDGER_KEY, {
                    "importer_version": "cartobot_repository_archive_v1",
                    "archive_sha256": "previously-imported",
                    "snapshot_id": "persisted-snapshot",
                    "source_files": 1,
                    "source_units": 1,
                    "map_assets": 1,
                    "records": {},
                })
                cached = import_cartobot_repository_archive(db, root_dir=tmp)
                self.assertEqual(cached["status"], "cached")
                self.assertEqual(cached["snapshot_id"], "persisted-snapshot")
            finally:
                db.close()


if __name__ == "__main__":
    unittest.main()
