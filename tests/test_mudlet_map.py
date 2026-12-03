import asyncio
import tempfile
import unittest
from pathlib import Path

from dod_bot_pkg.db import BotDatabase
from dod_bot_pkg.mudlet_map import ENV_DANGER, ENV_NORMAL, ENV_SECRET, MudletMapBuilder


class TestMudletMapBuilder(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = BotDatabase(Path(self.tmp.name) / "map_builder.db")
        self.db.upsert_area("Midgaard", "{ 1 30} Diku    Midgaard", level_range="1-30", rec_min_level=1, rec_max_level=30)
        self.db.upsert_area("Hobgoblin Keep", "{ 1 10} Creator Hobgoblin Keep", level_range="1-10", rec_min_level=1, rec_max_level=10)

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def test_emits_add_exit_unexplored_and_batches_without_targeting_existing_room(self) -> None:
        saved_rooms = [
            {"room_key": "1700::User Home::Midgaard", "vnum": 1700, "title": "User Home", "area": "Midgaard", "dangerous": 0},
            {"room_key": "1716::Temple Square::Midgaard", "vnum": 1716, "title": "Temple Square", "area": "Midgaard", "dangerous": 0},
            {"room_key": "1717::Northern Gate::Midgaard", "vnum": 1717, "title": "Northern Gate", "area": "Midgaard", "dangerous": 0},
        ]
        saved_exits = [
            {"from_room_key": "1716::Temple Square::Midgaard", "direction": "north", "to_vnum": 1717, "verified": 1, "is_secret": 0},
            {"from_room_key": "1716::Temple Square::Midgaard", "direction": "east", "to_vnum": None, "verified": 0, "is_secret": 0, "blocked_reason": None},
            {"from_room_key": "1700::User Home::Midgaard", "direction": "south", "to_vnum": 1716, "verified": 1, "is_secret": 0},
        ]
        # 1700 already exists in Mudlet map and was NOT created by the bot
        existing_mudlet = {
            1700: {"title": "My Custom Mudlet Room", "bot_created": False},
        }

        builder = MudletMapBuilder(self.db, batch_size=2)
        built = builder.build_operations(
            rooms=saved_rooms,
            exits=saved_exits,
            existing_mudlet_rooms=existing_mudlet,
            current_vnum=1716,
        )

        # Existing non-bot room 1700 must NEVER be targeted with add_room/update_room/set_exit/delete
        self.assertIn(1700, built.skipped_existing)
        mutating_vnums = {
            op.get("vnum") or op.get("from_vnum")
            for op in built.ops
            if op["op"] in ("add_room", "update_room", "set_exit", "delete_room")
        }
        self.assertNotIn(1700, mutating_vnums)
        self.assertFalse(any("delete" in op["op"] for op in built.ops))

        add_1716 = next(op for op in built.ops if op["op"] == "add_room" and op["vnum"] == 1716)
        self.assertEqual(add_1716["title"], "Temple Square")
        self.assertEqual(add_1716["area"], "Midgaard")
        self.assertEqual(add_1716["user_data"], {"dod_bot_created": "1"})
        self.assertEqual(add_1716["unexplored_exits"], ["east"])
        self.assertEqual(add_1716["env_id"], ENV_NORMAL)
        self.assertTrue(add_1716["display_only"])

        exit_op = next(op for op in built.ops if op["op"] == "set_exit" and op["from_vnum"] == 1716)
        self.assertEqual(exit_op["direction"], "north")
        self.assertEqual(exit_op["to_vnum"], 1717)

        center_op = built.ops[-1]
        self.assertEqual(center_op["op"], "center_view")
        self.assertEqual(center_op["vnum"], 1716)

        # Batched into small packets (batch_size=2) and all display_only
        batches = builder.chunk_operations(built.ops, batch_size=2)
        self.assertGreaterEqual(len(batches), 2)
        for b in batches:
            self.assertEqual(b["type"], "map")
            self.assertEqual(b["action"], "map_batch")
            self.assertTrue(b["display_only"])
            self.assertLessEqual(len(b["ops"]), 2)

        emitted: list[dict] = []

        async def emit(msg: dict) -> None:
            emitted.append(msg)

        sent_count = asyncio.run(builder.send_map_batches(emit, batches, delay_between_batches=0.0))
        self.assertEqual(sent_count, len(batches))
        self.assertEqual(len(emitted), len(batches))

    def test_changed_vnum_title_is_flagged_not_overwritten(self) -> None:
        rooms = [
            {"room_key": "999::Void Chamber::Midgaard", "vnum": 999, "title": "Void Chamber", "area": "Midgaard", "dangerous": 0},
            {"room_key": "999::Dusty Study::Midgaard", "vnum": 999, "title": "Dusty Study", "area": "Midgaard", "dangerous": 0},
        ]
        builder = MudletMapBuilder(self.db)
        built = builder.build_operations(rooms=rooms)

        add_ops = [op for op in built.ops if op["op"] == "add_room" and op["vnum"] == 999]
        update_ops = [op for op in built.ops if op["op"] == "update_room" and op["vnum"] == 999]
        flag_ops = [op for op in built.ops if op["op"] == "flag_title_change" and op["vnum"] == 999]

        self.assertEqual(len(add_ops), 1)
        self.assertEqual(add_ops[0]["title"], "Void Chamber")
        self.assertEqual(len(update_ops), 0)
        self.assertEqual(len(flag_ops), 1)
        self.assertEqual(flag_ops[0]["old_title"], "Void Chamber")
        self.assertEqual(flag_ops[0]["new_title"], "Dusty Study")
        self.assertEqual(len(built.title_flags), 1)

    def test_danger_and_secret_rooms_get_right_colours(self) -> None:
        r_safe = self.db.upsert_room(2001, "Keep Courtyard", "Hobgoblin Keep")
        r_danger = self.db.upsert_room(2002, "Spike Pit", "Hobgoblin Keep")
        self.db.flag_room_dangerous(r_danger, "deadly_trap")
        r_secret = self.db.upsert_room(2003, "False Wall Alcove", "Hobgoblin Keep")
        self.db.record_secret_discovery(r_secret, "crack", "search", "You find a secret passage east!", "east")
        self.db.upsert_room_exit(r_secret, "east", to_vnum=2004, is_secret=True, verified=True)

        builder = MudletMapBuilder(self.db)
        built = builder.build_operations(current_vnum=2001)
        by_vnum = {op["vnum"]: op for op in built.ops if op["op"] == "add_room"}

        self.assertEqual(by_vnum[2001]["color_role"], "normal")
        self.assertEqual(by_vnum[2001]["env_id"], ENV_NORMAL)

        self.assertEqual(by_vnum[2002]["color_role"], "danger")
        self.assertEqual(by_vnum[2002]["color"], "red")
        self.assertEqual(by_vnum[2002]["env_id"], ENV_DANGER)

        self.assertEqual(by_vnum[2003]["color_role"], "secret")
        self.assertEqual(by_vnum[2003]["color"], "magenta")
        self.assertEqual(by_vnum[2003]["env_id"], ENV_SECRET)
        self.assertIn("east", by_vnum[2003]["secret_exits"])

        secret_exit = next(
            op for op in built.ops if op["op"] == "set_exit" and op["from_vnum"] == 2003 and op["direction"] == "east"
        )
        self.assertTrue(secret_exit["is_secret"])
        self.assertEqual(secret_exit["color"], "magenta")


if __name__ == "__main__":
    unittest.main()
