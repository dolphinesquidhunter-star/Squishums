"""Decision-path tests for persistent Cartobot archive evidence."""
from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path

from dod_bot_pkg.command_gate import CommandGate
from dod_bot_pkg.db import BotDatabase
from dod_bot_pkg.hunting import HuntingManager


class RepositoryDecisionIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = BotDatabase(Path(self.tmp.name) / "brain.sqlite")

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def test_hunting_receives_archive_room_risk_as_advisory_metadata(self) -> None:
        room = self.db.upsert_room(200, "Old Crypt", "Test Area", visited=True)
        self.db.conn.execute(
            """
            CREATE TABLE cartobot_repository_records (
                dataset TEXT NOT NULL,
                record_key TEXT NOT NULL,
                source_path TEXT NOT NULL,
                source_url TEXT,
                record_json TEXT NOT NULL,
                snapshot_id TEXT NOT NULL,
                PRIMARY KEY(dataset, record_key)
            )
            """
        )
        for dataset, record in (
            ("rooms", {"vnum": 200, "visits": 43, "flags": "danger"}),
            ("death_rooms", {"vnum": 200, "name": "Old Crypt"}),
            ("unexplored_exit_rooms", {"vnum": 200, "name": "Old Crypt"}),
        ):
            self.db.conn.execute(
                """
                INSERT INTO cartobot_repository_records
                    (dataset, record_key, source_path, source_url, record_json, snapshot_id)
                VALUES (?, '200', 'fixture.jsonl', 'fixture://archive', ?, 'fixture-snapshot')
                """,
                (dataset, json.dumps(record)),
            )
        self.db.conn.commit()

        gate = CommandGate(self.db, lambda _cmd: asyncio.sleep(0, result=[]))
        hunting = HuntingManager(self.db, gate)
        forbidden, room_map = hunting._forbidden_room_keys({"level": 20})

        self.assertNotIn(room, forbidden)
        self.assertTrue(room_map[room]["archive_death_room"])
        self.assertTrue(room_map[room]["archive_unexplored_exit_room"])
        self.assertEqual(room_map[room]["archive_visit_count"], 43)
        self.assertEqual(room_map[room]["archive_source_flags"], "danger")
        self.assertEqual(room_map[room]["provenance"], "cartobot_repository_snapshot")


if __name__ == "__main__":
    unittest.main()
