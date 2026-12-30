from __future__ import annotations

import hashlib
import sqlite3
import struct
import tempfile
import unittest
from pathlib import Path

from dod_bot_pkg.db import BotDatabase
from dod_bot_pkg.knowledge_assets import (
    create_database_backup,
    import_map_assets,
    restore_database_backup,
)


def png_fixture(width: int = 320, height: int = 200) -> bytes:
    # Minimal synthetic PNG header sufficient for deterministic IHDR metadata testing.
    return (
        bytes([137, 80, 78, 71, 13, 10, 26, 10])
        + bytes([0, 0, 0, 13])
        + b"IHDR"
        + struct.pack(">II", width, height)
        + bytes([8, 2, 0, 0, 0])
        + bytes([0, 0, 0, 0])
    )


class TestKnowledgeAssetPersistence(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.database_path = self.root / "assets.db"
        self.db = BotDatabase(self.database_path)
        self.db.conn.execute(
            """
            INSERT INTO cartobot_areas (
                area, slug, room_count, unexplored_exits, danger_rooms,
                status_text, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            ("Test Area", "test-area", 1, 0, 0, "", "2026-12-30T00:00:00Z"),
        )
        self.db.conn.commit()
        self.capture_root = self.root / "capture"
        maps = self.capture_root / "maps"
        (maps / "screenshots" / "test-area").mkdir(parents=True)
        (maps / "visual").mkdir()
        (maps / "screenshots" / "test-area" / "test-area-region-1-floor-0.png").write_bytes(png_fixture())
        (maps / "visual" / "test-area.svg").write_text(
            '<svg xmlns="http://www.w3.org/2000/svg" width="120" height="80" viewBox="0 0 120 80"><rect width="10" height="10"/></svg>',
            encoding="utf-8",
        )
        (maps / "test-area.dot").write_text(
            'digraph "Test Area" { room_a -> room_b; }',
            encoding="utf-8",
        )
        (maps / "ALL_AREA_MAPS.dot").write_text(
            'digraph "All Areas" { area_a -> area_b; }',
            encoding="utf-8",
        )

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def test_asset_bytes_hash_metadata_and_exact_area_link_persist(self) -> None:
        summary = import_map_assets(self.db, self.capture_root, source_commit="synthetic-test-commit")
        self.assertEqual(summary["files_discovered"], 4)
        self.assertEqual(summary["counts"]["inserted"], 4)
        self.assertEqual(summary["rejected_count"], 0)

        png_record = next(x for x in summary["records"] if x["format"] == "png")
        stored = self.db.get_knowledge_asset(png_record["asset_id"])
        expected = png_fixture()
        self.assertEqual(stored["content"], expected)
        self.assertEqual(stored["source_sha256"], hashlib.sha256(expected).hexdigest())
        self.assertEqual(stored["byte_size"], len(expected))
        self.assertEqual((stored["width"], stored["height"]), (320, 200))
        self.assertEqual(stored["area_slug"], "test-area")
        self.assertEqual(stored["area_name"], "Test Area")
        self.assertIsNone(stored["room_vnum"])
        self.assertEqual(stored["location_status"], "exact_area_room_unspecified")

        overview = next(x for x in summary["records"] if x["source_path"].endswith("ALL_AREA_MAPS.dot"))
        self.assertIsNone(overview["area_slug"])
        self.assertEqual(overview["location_status"], "unresolved")

    def test_repeat_import_is_idempotent_and_changed_bytes_create_a_version(self) -> None:
        first = import_map_assets(self.db, self.capture_root, source_commit="synthetic-test-commit")
        second = import_map_assets(self.db, self.capture_root, source_commit="synthetic-test-commit")
        self.assertEqual(second["counts"]["inserted"], 0)
        self.assertEqual(second["counts"]["new_version"], 0)
        self.assertEqual(second["counts"]["unchanged"], 4)

        svg = self.capture_root / "maps" / "visual" / "test-area.svg"
        svg.write_text(
            '<svg xmlns="http://www.w3.org/2000/svg" width="140" height="80" viewBox="0 0 140 80"/>',
            encoding="utf-8",
        )
        third = import_map_assets(self.db, self.capture_root, source_commit="synthetic-test-commit-2")
        self.assertEqual(third["counts"]["new_version"], 1)
        svg_versions = [
            row for row in self.db.list_knowledge_assets()
            if row["source_path"] == "maps/visual/test-area.svg"
        ]
        self.assertEqual(len(svg_versions), 2)
        self.assertEqual(len({row["source_sha256"] for row in svg_versions}), 2)

    def test_backup_restore_reverts_asset_ingestion(self) -> None:
        self.db.close()
        backup_path = self.root / "before-assets.db"
        backup_summary = create_database_backup(self.database_path, backup_path)
        self.assertEqual(backup_summary["backup_bytes"], self.database_path.stat().st_size)

        db = BotDatabase(self.database_path, require_existing=True, verify_integrity=True)
        summary = import_map_assets(db, self.capture_root, source_commit="synthetic-test-commit")
        self.assertEqual(summary["counts"]["inserted"], 4)
        db.close()

        restore = restore_database_backup(backup_path, self.database_path)
        self.assertEqual(restore["integrity_check"], "ok")
        restored = BotDatabase(self.database_path, require_existing=True, verify_integrity=True)
        try:
            self.assertEqual(restored.list_knowledge_assets(), [])
        finally:
            restored.close()

        # Reopen for tearDown.
        self.db = BotDatabase(self.database_path, require_existing=True, verify_integrity=True)


if __name__ == "__main__":
    unittest.main()
