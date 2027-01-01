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

    def test_one_way_drop_requires_escape_capability_and_verified_hp(self) -> None:
        async def noop_transport(cmd: str) -> list[str]:
            return []

        gate = CommandGate(self.db, noop_transport)
        mapper = WorldMapper(self.db, gate, mirror_to_mudlet=False)
        src = self.db.upsert_room(501, "Drop Ledge", "Test Depth", visited=True)
        dst = self.db.upsert_room(502, "Lower Pit", "Test Depth", visited=True)
        self.db.upsert_room_exit(src, "down", dst, verified=True)
        self.db.mark_exit_one_way(src, "down")
        self.db.update_character_vitals(
            char_name="Test", class_name="Warrior", level=10,
            hp_cur=100, hp_max=100, room_key=src, room_vnum=501, room_area="Test Depth",
        )
        allowed, reason = mapper.check_provision_below(src, "down")
        self.assertFalse(allowed)
        self.assertEqual(reason, "one_way_without_verified_escape")

        self.db.upsert_consumable(
            item_key="return_scroll",
            item_name="scroll of return",
            keyword="return",
            item_type="scroll",
            role="recall",
            count=1,
            identified=True,
        )
        allowed_one_scroll, reason_one_scroll = mapper.check_provision_below(src, "down")
        self.assertFalse(allowed_one_scroll)
        self.assertEqual(reason_one_scroll, "one_way_without_verified_escape")

        self.db.upsert_consumable(
            item_key="return_scroll",
            item_name="scroll of return",
            keyword="return",
            item_type="scroll",
            role="recall",
            count=2,
            identified=True,
        )
        allowed_two_scrolls, reason_two_scrolls = mapper.check_provision_below(src, "down")
        self.assertTrue(allowed_two_scrolls)
        self.assertEqual(reason_two_scrolls, "provisioned")

        # A known recall skill with unknown current resource is not a verified escape.
        self.db.upsert_consumable(
            item_key="return_scroll",
            item_name="scroll of return",
            keyword="return",
            item_type="scroll",
            role="recall",
            count=0,
            identified=True,
        )
        self.db.update_character_vitals(
            class_name="Cleric", hp_cur=100, resource_cur=10, resource_max=100
        )
        self.db.conn.execute("UPDATE character_state SET hp_max = NULL WHERE id = 1")
        self.db.conn.commit()
        self.db.upsert_skill("Cleric", "Spell", 1, "word of recall", 100)
        self.db.upsert_character_skill(
            char_name="Test", class_name="Cleric", skill_type="Spell",
            skill_name="word of recall", unlocked_level=1, current_pct=100,
            adept_pct=100, category="survival",
        )
        allowed_unknown_hp, reason_unknown_hp = mapper.check_provision_below(src, "down")
        self.assertFalse(allowed_unknown_hp)
        self.assertEqual(reason_unknown_hp, "unknown_hp_before_one_way_drop")

    def test_unclassified_down_exit_without_verified_return_is_not_assumed_safe(self) -> None:
        async def noop_transport(cmd: str) -> list[str]:
            return []

        gate = CommandGate(self.db, noop_transport)
        mapper = WorldMapper(self.db, gate, mirror_to_mudlet=False)
        src = self.db.upsert_room(513, "Unknown Drop", "Test Depth", visited=True)
        dst = self.db.upsert_room(514, "Lower Chamber", "Test Depth", visited=True)
        self.db.upsert_room_exit(src, "down", dst, verified=True)
        # Deliberately do not mark the exit one-way and do not create a verified reverse.
        self.db.update_character_vitals(
            char_name="Test",
            class_name="Warrior",
            level=10,
            hp_cur=100,
            hp_max=100,
            room_key=src,
            room_vnum=513,
            room_area="Test Depth",
        )

        allowed, reason = mapper.check_provision_below(src, "down")
        self.assertFalse(allowed)
        self.assertEqual(reason, "one_way_without_verified_escape")

    def test_step_move_cannot_bypass_one_way_provision_gate(self) -> None:
        sent: list[str] = []

        async def transport(cmd: str) -> list[str]:
            sent.append(cmd)
            return []

        gate = CommandGate(self.db, transport)
        mapper = WorldMapper(self.db, gate, mirror_to_mudlet=False)
        src = self.db.upsert_room(511, "Upper Ledge", "Test Depth", visited=True)
        dst = self.db.upsert_room(512, "Lower Pit", "Test Depth", visited=True)
        self.db.upsert_room_exit(src, "down", dst, verified=True)
        self.db.mark_exit_one_way(src, "down")
        self.db.update_character_vitals(
            char_name="Test",
            class_name="Warrior",
            level=10,
            hp_cur=100,
            hp_max=100,
            room_key=src,
            room_vnum=511,
            room_area="Test Depth",
        )
        mapper.current_room_key = src

        ok, room_key = asyncio.run(mapper.step_move("down"))
        self.assertFalse(ok)
        self.assertEqual(room_key, src)
        self.assertEqual(sent, [])
        self.assertEqual(mapper.last_stop_reason, "pre_move_provision:one_way_without_verified_escape")

    def test_escape_pocket_does_not_claim_success_on_partial_path(self) -> None:
        async def noop_transport(cmd: str) -> list[str]:
            return []

        gate = CommandGate(self.db, noop_transport)
        mapper = WorldMapper(self.db, gate, mirror_to_mudlet=False)
        start = self.db.upsert_room(601, "Trap Pocket", "Test Depth", visited=True)
        middle = self.db.upsert_room(602, "Narrow Passage", "Test Depth", visited=True)
        safe = self.db.upsert_room(603, "Safe Clearing", "Test Depth", visited=True)
        self.db.update_character_vitals(room_key=start, room_vnum=601, room_area="Test Depth")
        mapper.current_room_key = start
        mapper.find_escape_path = lambda _start: [("east", middle), ("east", safe)]

        escape_flags: list[bool] = []

        async def fake_step_move(
            direction: str,
            expected_to_key: str | None = None,
            *,
            allow_one_way_escape: bool = False,
        ):
            escape_flags.append(allow_one_way_escape)
            mapper.current_room_key = expected_to_key
            room = self.db.get_room(expected_to_key)
            self.db.update_character_vitals(
                room_key=expected_to_key,
                room_vnum=room.get("vnum"),
                room_title=room.get("title"),
                room_area=room.get("area"),
            )
            return True, expected_to_key

        mapper.step_move = fake_step_move
        result = asyncio.run(mapper.escape_pocket(max_steps=1))
        self.assertFalse(result["escaped"])
        self.assertEqual(result["reason"], "escape_path_incomplete_or_destination_not_safe")
        self.assertEqual(result["room_key"], middle)
        self.assertEqual(escape_flags, [True])

    def test_transport_dock_cue_does_not_substitute_for_requested_destination(self) -> None:
        async def noop_transport(cmd: str) -> list[str]:
            return []

        gate = CommandGate(self.db, noop_transport)
        mapper = WorldMapper(self.db, gate, mirror_to_mudlet=False)
        home = self.db.upsert_room(701, "Home Dock", "Home", visited=True)
        wrong = self.db.upsert_room(702, "Wrong Port", "Other Port", visited=True)
        self.db.update_character_vitals(room_key=home, room_vnum=701, room_area="Home")
        mapper.current_room_key = home
        mapper.plan_travel_methods = lambda **kwargs: [
            {
                "feasible": True,
                "method": "transport",
                "command": "board ferry",
                "dest_area": kwargs.get("destination_area"),
                "dest_room_key": kwargs.get("goal_room_key"),
            }
        ]

        async def fake_board_transport(_command: str):
            mapper.current_room_key = wrong
            self.db.update_character_vitals(room_key=wrong, room_vnum=702, room_area="Other Port")
            return {
                "boarded": True, "docked": True, "room_key": wrong,
                "dest_area": "Other Port",
            }

        mapper.board_transport = fake_board_transport
        result = asyncio.run(mapper.travel_to_destination(destination_area="Target Port"))
        self.assertFalse(result["arrived"])

        # Matching the requested area is not enough when an exact room was requested too.
        result_exact_room = asyncio.run(
            mapper.travel_to_destination(
                destination_area="Other Port",
                goal_room_key="703::Requested Room::Other Port",
            )
        )
        self.assertFalse(result_exact_room["arrived"])

    def test_area_match_does_not_satisfy_exact_walk_room_target(self) -> None:
        async def noop_transport(cmd: str) -> list[str]:
            return []

        gate = CommandGate(self.db, noop_transport)
        mapper = WorldMapper(self.db, gate, mirror_to_mudlet=False)
        current = self.db.upsert_room(711, "Current Port Room", "Other Port", visited=True)
        self.db.upsert_room(712, "Requested Room", "Other Port", visited=True)
        self.db.update_character_vitals(room_key=current, room_vnum=711, room_area="Other Port")
        mapper.current_room_key = current
        mapper.plan_travel_methods = lambda **_kwargs: [
            {"feasible": True, "method": "walk_path", "goal_room_key": "712::Requested Room::Other Port"}
        ]

        async def fake_navigate_to(_goal: str, max_steps: int = 35):
            return {"arrived": False, "room_key": current, "reason": "blocked"}

        mapper.navigate_to = fake_navigate_to
        result = asyncio.run(
            mapper.travel_to_destination(
                destination_area="Other Port",
                goal_room_key="712::Requested Room::Other Port",
            )
        )
        self.assertFalse(result["arrived"])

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
