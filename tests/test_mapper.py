import asyncio
import json
import tempfile
import unittest
from pathlib import Path

from dod_bot_pkg.command_gate import CommandGate
from dod_bot_pkg.db import BotDatabase
from dod_bot_pkg.mapper import WorldMapper, find_shortest_path


class TestWorldMapper(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = BotDatabase(Path(self.tmp.name) / "test.db")
        self.db.update_character_vitals(level=20)

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def test_hunting_route_penalizes_historical_death_room_without_changing_default_routes(self) -> None:
        start = self.db.upsert_room(1, "Start", "Test Area", visited=True)
        death = self.db.upsert_room(2, "Historical Death Room", "Test Area", visited=True)
        safe = self.db.upsert_room(4, "Safe Detour", "Test Area", visited=True)
        goal = self.db.upsert_room(3, "Goal", "Test Area", visited=True)
        self.db.upsert_room_exit(from_room_key=start, direction="east", to_room_key=death, verified=True)
        self.db.upsert_room_exit(from_room_key=death, direction="east", to_room_key=goal, verified=True)
        self.db.upsert_room_exit(from_room_key=start, direction="north", to_room_key=safe, verified=True)
        self.db.upsert_room_exit(from_room_key=safe, direction="east", to_room_key=goal, verified=True)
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
        self.db.conn.execute(
            """
            INSERT INTO cartobot_repository_records
                (dataset, record_key, source_path, source_url, record_json, snapshot_id)
            VALUES ('death_rooms', '2', 'data/death-rooms.jsonl', 'fixture://death-room',
                    ?, 'fixture-snapshot')
            """,
            (json.dumps({"vnum": 2, "name": "Historical Death Room"}),),
        )
        self.db.conn.commit()

        default_path = find_shortest_path(self.db, start, goal, avoid_dangerous=True)
        cautious_path = find_shortest_path(
            self.db,
            start,
            goal,
            avoid_dangerous=True,
            repository_death_room_penalty=100,
        )
        self.assertEqual(default_path, [("east", death), ("east", goal)])
        self.assertEqual(cautious_path, [("north", safe), ("east", goal)])

    def test_100_rooms_exploration_and_refused_move_blocked(self) -> None:
        # Linear world 1..100 connected east/west, plus a permanently blocked 'north' wall in room 1
        cur_vnum = 1
        sent: list[str] = []

        async def transport(cmd: str) -> list[str]:
            nonlocal cur_vnum
            sent.append(cmd)
            if cmd == "east" and cur_vnum < 100:
                cur_vnum += 1
            elif cmd == "west" and cur_vnum > 1:
                cur_vnum -= 1
            elif cmd == "north":
                self.db.update_character_vitals(room_vnum=cur_vnum)
                return ["Alas, you cannot go that way."]

            self.db.update_character_vitals(room_vnum=cur_vnum)
            exits = []
            if cur_vnum < 100:
                exits.append("east")
            if cur_vnum > 1:
                exits.append("west")
            return [
                f"Hallway Segment {cur_vnum}",
                "Stone corridor stretching cleanly.",
                f"[Exits: {' '.join(exits)}]",
            ]

        gate = CommandGate(self.db, transport)
        mapper = WorldMapper(self.db, gate, is_stopped=lambda: False, mirror_to_mudlet=False)
        self.db.update_character_vitals(room_vnum=1)

        asyncio.run(mapper.sync_current_room("Grand Citadel"))
        asyncio.run(mapper.explore(max_steps=110))

        count = self.db.conn.execute("SELECT COUNT(*) FROM rooms").fetchone()[0]
        self.assertEqual(count, 100)

        r1 = "1::Hallway Segment 1::Grand Citadel"
        r100 = "100::Hallway Segment 100::Grand Citadel"
        path = find_shortest_path(self.db, r1, r100)
        self.assertIsNotNone(path)
        assert path is not None
        self.assertEqual(len(path), 99)

        # Refused move 'north' in room 1: first attempt refuses and marks exit blocked, subsequent step_move never sends
        self.db.update_character_vitals(room_vnum=1, room_key=r1)
        mapper.current_room_key = r1
        ok1, _ = asyncio.run(mapper.step_move("north"))
        self.assertFalse(ok1)
        ok2, _ = asyncio.run(mapper.step_move("north"))
        self.assertFalse(ok2)
        self.assertEqual(sent.count("north"), 1)

    def test_secret_exit_discovery_and_desync_recovery(self) -> None:
        self.db.upsert_help_topic("SEARCH", 0, ["SEARCH"], "SEARCH", body_plain="Syntax: search")
        self.db.upsert_help_topic("EXAMINE", 0, ["EXAMINE"], "EXAMINE", body_plain="Syntax: examine <obj>")
        cur_vnum = 10

        async def transport(cmd: str) -> list[str]:
            nonlocal cur_vnum
            if cmd == "look":
                self.db.update_character_vitals(room_vnum=cur_vnum)
                return [
                    "Dusty Study",
                    "A loose stone in the west wall conceals a secret crack.",
                    "[Exits: east]",
                ]
            if cmd == "search":
                return ["You discover a secret passage leading west!"]
            if cmd == "east":
                # Simulate unexpected teleport to room 999 -> triggers desync recovery
                cur_vnum = 999
                self.db.update_character_vitals(room_vnum=999)
                return [
                    "Void Chamber",
                    "You drifted unexpectedly.",
                    "[Exits: north]",
                ]
            return []

        gate = CommandGate(self.db, transport)
        mapper = WorldMapper(self.db, gate, mirror_to_mudlet=False)
        self.db.update_character_vitals(room_vnum=10)
        k10 = asyncio.run(mapper.sync_current_room("Old Tower"))
        assert k10 is not None
        ex_w = self.db.get_room_exit(k10, "west")
        self.assertIsNotNone(ex_w)
        assert ex_w is not None
        self.assertEqual(ex_w["is_secret"], 1)

        ok, recovered = asyncio.run(
            mapper.step_move("east", expected_to_key="11::Expected Hall::Old Tower")
        )
        self.assertFalse(ok)
        self.assertEqual(recovered, "999::Dusty Study::Old Tower")


if __name__ == "__main__":
    unittest.main()
