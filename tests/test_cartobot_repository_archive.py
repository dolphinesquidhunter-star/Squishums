"""Integration tests for the checked-in Cartobot repository archive and map assets."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from dod_bot_pkg.db import BotDatabase
from dod_bot_pkg.repository_knowledge import import_cartobot_repository_archive


class TestCartobotRepositoryArchive(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = BotDatabase(Path(self.tmp.name) / "cartobot_repository_archive.db")

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def test_full_capture_indexes_records_assets_and_nested_screenshot_metadata(self) -> None:
        root = Path(__file__).resolve().parents[1]
        archive = root / "knowledge" / "cartobot" / "site-capture" / "2026-12-28"
        self.assertTrue(archive.is_dir(), f"Cartobot capture missing: {archive}")

        imported = import_cartobot_repository_archive(self.db, root_dir=root)
        self.assertEqual(imported["status"], "imported")
        self.assertTrue(imported["imported"])
        self.assertEqual(imported["source_files"], 195)
        self.assertEqual(imported["map_assets"], 185)
        self.assertGreaterEqual(imported["source_units"], 5991)

        count = lambda table: int(
            self.db.conn.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0]
        )
        self.assertEqual(count("cartobot_repository_sources"), 195)
        self.assertEqual(count("cartobot_repository_records"), 5991)
        self.assertEqual(count("cartobot_repository_map_assets"), 185)
        self.assertEqual(count("cartobot_areas"), 46)
        self.assertGreaterEqual(count("cartobot_rooms"), 2587)

        screenshot_count = count_where = int(
            self.db.conn.execute(
                "SELECT COUNT(*) FROM cartobot_repository_map_assets WHERE asset_type = 'screenshot'"
            ).fetchone()[0]
        )
        self.assertEqual(screenshot_count, 124)
        with_metadata = int(
            self.db.conn.execute(
                "SELECT COUNT(*) FROM cartobot_repository_map_assets "
                "WHERE asset_type = 'screenshot' AND panel IS NOT NULL AND heading IS NOT NULL "
                "AND area_slug IS NOT NULL AND source_url IS NOT NULL"
            ).fetchone()[0]
        )
        self.assertEqual(with_metadata, 124, "Every captured screenshot should retain its area/panel metadata")

        sample = self.db.conn.execute(
            "SELECT asset_path, area_slug, source_url, panel, heading "
            "FROM cartobot_repository_map_assets WHERE asset_type = 'screenshot' "
            "ORDER BY asset_path LIMIT 1"
        ).fetchone()
        self.assertIsNotNone(sample)
        self.assertTrue(sample["asset_path"].startswith("knowledge/cartobot/site-capture/2026-12-28/maps/screenshots/"))
        self.assertTrue(sample["area_slug"])
        self.assertTrue(sample["source_url"])
        self.assertIsNotNone(sample["panel"])
        self.assertTrue(sample["heading"])

        # Re-importing the exact same capture must be a no-op.
        second = import_cartobot_repository_archive(self.db, root_dir=root)
        self.assertEqual(second["status"], "unchanged")
        self.assertFalse(second["imported"])
        self.assertEqual(count("cartobot_repository_sources"), 195)
        self.assertEqual(count("cartobot_repository_records"), 5991)
        self.assertEqual(count("cartobot_repository_map_assets"), 185)
        self.assertEqual(self.db.conn.execute("PRAGMA integrity_check").fetchone()[0], "ok")


if __name__ == "__main__":
    unittest.main()
