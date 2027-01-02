import asyncio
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


    def test_expected_destination_area_requires_live_where_when_vnum_title_collide(self) -> None:
        from types import SimpleNamespace

        expected_key = self.db.upsert_room(1777, "Twin Hall", "Hobgoblin Keep", visited=True)
        self.db.upsert_room(1777, "Twin Hall", "Unrelated Area", visited=True)
        self.db.upsert_command_registry(command_name="where", help_verified=True)

        async def transport(command: str) -> list[str]:
            if command == "where":
                return ["You are currently in Unrelated Area."]
            return []

        mapper = WorldMapper(
            self.db,
            CommandGate(self.db, transport),
            mirror_to_mudlet=False,
        )
        expected = self.db.get_room(expected_key)
        parsed = SimpleNamespace(area_banner=None, area_hint=None, title="Twin Hall")
        self.assertFalse(
            asyncio.run(mapper._expected_room_area_confirmed(expected, parsed, 1777))
        )

    def test_verified_route_stops_after_first_failed_move(self) -> None:
        gate = CommandGate(self.db, lambda cmd: asyncio.sleep(0, result=[]))
        mapper = WorldMapper(self.db, gate, mirror_to_mudlet=False)
        sent: list[tuple[str, str]] = []

        async def fake_step_move(direction: str, expected_to_key: str | None = None):
            sent.append((direction, str(expected_to_key or "")))
            if direction == "west":
                return False, mapper.current_room_key
            return True, expected_to_key

        mapper.step_move = fake_step_move
        path = [
            ("west", "2::Intermediate Room::Test Area"),
            ("south", "3::Safe Room::Test Area"),
        ]
        steps, completed = asyncio.run(mapper._walk_verified_path(path))

        self.assertEqual(steps, 1)
        self.assertFalse(completed)
        self.assertEqual(
            sent,
            [("west", "2::Intermediate Room::Test Area")],
        )


if __name__ == "__main__":
    unittest.main()
