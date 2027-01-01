from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path

from dod_bot_pkg.bootstrap import BootstrapManager
from dod_bot_pkg.catalogue import CatalogueManager
from dod_bot_pkg.command_gate import CommandGate
from dod_bot_pkg.db import BotDatabase
from dod_bot_pkg.equipment import EquipmentManager
from dod_bot_pkg.mapper import WorldMapper
from dod_bot_pkg.skills import SkillsManager
from dod_bot_pkg.survival import SurvivalPlanner


class LiveHilorexRouteTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = BotDatabase(str(Path(self.tmp.name) / "route.db"))
        self.now = [1000.0]

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def _clock(self) -> float:
        return self.now[0]

    def _build(self, start_vnum, rooms, edges):
        room_keys = {}
        for vnum, title, description, exits in rooms:
            room_keys[vnum] = self.db.upsert_room(
                vnum,
                title,
                "Hobgoblin Keep",
                description=description,
                exits_raw=f"Exits: {exits}",
                visited=True,
            )
        for source, direction, target in edges:
            self.db.upsert_room_exit(
                from_room_key=room_keys[source],
                direction=direction,
                to_room_key=room_keys[target],
                to_vnum=target,
                verified=True,
            )
        self.db.update_character_vitals(
            char_name="Testi",
            class_name="Angel",
            level=2,
            hp_cur=38,
            hp_max=38,
            resource_type="mana",
            resource_cur=106,
            resource_max=106,
            mv_cur=210,
            mv_max=210,
            room_key=room_keys[start_vnum],
            room_vnum=start_vnum,
            room_title=next(x[1] for x in rooms if x[0] == start_vnum),
            room_area="Hobgoblin Keep",
        )
        current = {"vnum": start_vnum}
        sent = []

        async def transport(command):
            sent.append(command)
            if command == "look":
                vnum = current["vnum"]
            elif command in ("southwest", "up", "west"):
                target = {
                    (1732, "southwest"): 1731,
                    (1731, "southwest"): 1716,
                    (1716, "up"): 1713,
                    (1713, "west"): 1605,
                }.get((current["vnum"], command))
                if target is None:
                    return ["You cannot go that way."]
                current["vnum"] = target
                self.db.update_character_vitals(
                    room_key=room_keys[target],
                    room_vnum=target,
                    room_title=next(x[1] for x in rooms if x[0] == target),
                    room_area="Hobgoblin Keep",
                )
                vnum = target
            else:
                return ["Ok."]
            room = next(x for x in rooms if x[0] == vnum)
            return [room[1], room[2], f"Exits: {room[3]}"]

        gate = CommandGate(self.db, transport, clock=self._clock)
        survival = SurvivalPlanner(self.db, gate, clock=self._clock)
        skills = SkillsManager(self.db, gate, survival)
        catalogue = CatalogueManager(self.db, gate, survival, clock=self._clock)
        equipment = EquipmentManager(self.db, gate, survival, catalogue=catalogue)
        mapper = WorldMapper(self.db, gate, clock=self._clock)
        bootstrap = BootstrapManager(
            self.db, gate, mapper, equipment, skills, survival,
            clock=self._clock, step_timeout_sec=90.0,
        )
        return bootstrap, sent

    def test_southwest_twice_returns_to_underground_hideout_1716(self):
        rooms = [
            (1732, "Hilorex's Smithy", "Gurg is forging weapons.", "southwest"),
            (1731, "A Plain Underground Room, before the Smithy", "A chest full of armor lies open.", "northeast southwest"),
            (1716, "Underground Hideout", "A cramped hideout with a ladder.", "south west up down northeast southwest"),
        ]
        bootstrap, sent = self._build(
            1732,
            rooms,
            [(1732, "southwest", 1731), (1731, "southwest", 1716)],
        )
        result = asyncio.run(bootstrap._step_return_to_avatar())
        self.assertEqual(result["status"], "done", result)
        self.assertEqual(result["detail"]["room_vnum"], 1716)
        self.assertEqual(result["detail"]["path"], ["southwest", "southwest"])
        self.assertEqual([x for x in sent if x == "southwest"], ["southwest", "southwest"])

    def test_up_then_west_is_verified_at_hidden_tunnel_1713_and_courtyard_1605(self):
        rooms = [
            (1716, "Underground Hideout", "A cramped hideout with a ladder.", "south west up down northeast southwest"),
            (1713, "Hidden Tunnel", "A narrow tunnel beneath the keep.", "down west"),
            (1605, "Southeast Outer Courtyard", "The southeast courtyard is open to the sky.", "east north west"),
        ]
        bootstrap, sent = self._build(
            1716,
            rooms,
            [(1716, "up", 1713), (1713, "west", 1605)],
        )
        result = asyncio.run(bootstrap._step_starter_hunting_route())
        self.assertEqual(result["status"], "done", result)
        self.assertEqual(result["detail"]["path"], ["up", "west"])
        self.assertEqual(result["detail"]["room_vnum"], 1605)
        self.assertTrue(result["detail"]["live_verified"])
        self.assertEqual([x for x in sent if x in ("up", "west")], ["up", "west"])


if __name__ == "__main__":
    unittest.main()
