import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from db import BotDatabase
from mapper import WorldMapper, find_shortest_path


class FakeWorld:
    """105-room simulated MUD graph with reused vnum, locked door, secret exit, and desync."""

    def __init__(self) -> None:
        self.rooms: dict[int, dict] = {}
        # Build chain of rooms 1..105 (east/west), with room 50 having a secret north exit to 200,
        # room 20 having a closed/locked door east (unlocked with inventory key),
        # and room 105 reusing vnum 1 in a different area ("Mirror Zone").
        for i in range(1, 106):
            exits = {}
            if i > 1:
                exits["west"] = i - 1
            if i < 105:
                exits["east"] = i + 1
            desc = "A carved stone corridor."
            if i == 50:
                desc = "There is a loose brick in the north wall."
            self.rooms[i] = {
                "vnum": i if i < 105 else 1,  # Room 105 reuses vnum 1!
                "title": f"Room {i}",
                "area": "Midgaard" if i < 105 else "Mirror Zone",
                "desc": desc,
                "exits": exits,
                "closed_east": (i == 20),
                "locked_east": (i == 20),
                "secret_north_revealed": False,
            }
        self.rooms[200] = {
            "vnum": 200,
            "title": "Hidden Vault",
            "area": "Midgaard",
            "desc": "A forgotten treasure vault.",
            "exits": {"south": 50},
            "closed_east": False,
            "locked_east": False,
            "secret_north_revealed": False,
        }
        self.current_node = 1
        self.force_desync_once = False
        self.mudlet_events: list[dict] = []

    def _render_look(self, node_id: int) -> tuple[list[str], int]:
        r = self.rooms[node_id]
        ex_parts = []
        for d in r["exits"]:
            if d == "east" and r["closed_east"]:
                ex_parts.append(f"{d} [closed]")
            else:
                ex_parts.append(d)
        if node_id == 50 and r["secret_north_revealed"]:
            ex_parts.append("north")
        lines = [
            "(avg mob level 12, recommended 1-20)" if node_id == 1 else "",
            r["title"],
            r["desc"],
            f"[Exits: {' '.join(ex_parts)}]",
        ]
        return [l for l in lines if l], r["vnum"]

    async def run_cmd(self, cmd: str) -> tuple[list[str], int]:
        r = self.rooms[self.current_node]
        if cmd == "look":
            return self._render_look(self.current_node)
        if cmd == "search" or cmd.startswith("examine "):
            if self.current_node == 50:
                r["secret_north_revealed"] = True
                r["exits"]["north"] = 200
                return ["You find a hidden passage to the north!"], r["vnum"]
            return ["You find nothing unusual."], r["vnum"]
        if cmd == "open east" and self.current_node == 20:
            if r["locked_east"]:
                return ["It is locked."], r["vnum"]
            r["closed_east"] = False
            return ["You open the door."], r["vnum"]
        if cmd == "unlock east" and self.current_node == 20:
            r["locked_east"] = False
            return ["*Click*"], r["vnum"]
        if cmd in r["exits"] or (self.current_node == 50 and cmd == "north" and r["secret_north_revealed"]):
            if cmd == "east" and r["closed_east"]:
                return ["The door is closed."], r["vnum"]
            if self.force_desync_once:
                self.force_desync_once = False
                self.current_node = 10
                return self._render_look(10)
            self.current_node = r["exits"][cmd]
            return self._render_look(self.current_node)
        return ["Alas, you cannot go that way."], r["vnum"]

    async def emit_mudlet(self, payload: dict) -> None:
        self.mudlet_events.append(payload)


class TestWorldMapper(unittest.IsolatedAsyncioTestCase):
    async def test_105_rooms_pathfinding_secret_door_danger_and_desync(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = BotDatabase(os.path.join(tmp, "map.db"))
            db.update_character_vitals(level=20, class_name="Thief")
            # Seed verified search/examine commands & skill in DB
            db.upsert_help_topic("SEARCH", 1, ["SEARCH"], "SEARCH", body_plain="search")
            db.upsert_help_topic("EXAMINE", 1, ["EXAMINE"], "EXAMINE", body_plain="examine")
            db.upsert_skill("Thief", "Skill", 5, "detect hidden", 95)

            world = FakeWorld()
            mapper = WorldMapper(
                db=db,
                run_cmd=world.run_cmd,
                is_stopped=lambda: False,
                emit_mudlet=world.emit_mudlet,
            )

            steps = await mapper.explore(max_steps=400, inventory_items=["brass key"])
            self.assertGreaterEqual(steps, 100)

            # 1. Verify >= 105 rooms mapped, including reused vnum 1 isolated by (vnum, title, area)
            counts = db.get_table_counts_report()
            self.assertGreaterEqual(counts["rooms"], 105)
            vnum1_rooms = db.get_rooms_by_vnum(1)
            self.assertEqual(len(vnum1_rooms), 2)

            # 2. Verify secret exit at room 50 was discovered & logged
            disc = db.conn.execute("SELECT * FROM secret_discoveries WHERE discovered_exit_dir = 'north'").fetchall()
            self.assertGreaterEqual(len(disc), 1)

            # 3. Verify pathfinding between any two visited rooms
            start_key = "1::Room 1::Unknown Area"
            vault_key = "200::Hidden Vault::Unknown Area"
            path = find_shortest_path(db, start_key, vault_key)
            self.assertIsNotNone(path)
            assert path is not None
            self.assertEqual(path[-1][1], vault_key)

            # 4. Verify danger flag excludes room from pathfinding
            danger_key = "30::Room 30::Unknown Area"
            self.assertTrue(mapper.record_combat_damage_check(danger_key, hp_before=100, hp_after=40, hp_max=100))
            path_avoiding = find_shortest_path(db, start_key, vault_key, avoid_dangerous=True)
            self.assertIsNone(path_avoiding)

            # 5. Verify desync recovery stops, re-looks, and updates room_key
            world.current_node = 1
            await mapper.sync_current_room()
            world.force_desync_once = True
            ok, synced = await mapper.step_move("east", expected_to_key="2::Room 2::Unknown Area")
            self.assertFalse(ok)
            self.assertEqual(synced, "10::Room 10::Unknown Area")

            # 6. Verify Mudlet mapper mirror received room packets
            self.assertGreaterEqual(len(world.mudlet_events), 100)
            db.close()


if __name__ == "__main__":
    unittest.main()
