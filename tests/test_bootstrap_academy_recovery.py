"""Regression tests for live run 53044803967: startup began in the Training Room."""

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

ROOMS = {
    1729: ("Training Room", "This is where you practice.", {"east": 1716}),
    1716: (
        "Underground Hideout",
        "This room is fairly cramped, with rough rock walls.",
        {"west": 1729, "northeast": 1731, "southwest": 1730},
    ),
    1731: (
        "A Plain Underground Room, before the Smithy",
        "Smoke drifts from the smithy. A small iron chest lies open.",
        {"northeast": 1732, "southwest": 1716},
    ),
}


class AcademyRecoveryTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db = BotDatabase(str(Path(self._tmp.name) / "t.db"))
        self.now = [100.0]
        self.vnum = 1729
        self.sent: list[str] = []

        async def transport(cmd: str) -> list[str]:
            self.sent.append(cmd)
            self.now[0] += 3.0
            if cmd == "where":
                return ["You are currently in Hobgoblin Keep."]
            exits = ROOMS[self.vnum][2]
            if cmd in exits:
                self.vnum = exits[cmd]
            elif cmd != "look":
                return ["Huh?"]
            title, desc, exits = ROOMS[self.vnum]
            self.db.update_character_vitals(room_vnum=self.vnum)
            return [title, desc, f"Exits: {' '.join(exits)}."]

        self.db.update_character_vitals(
            char_name="Testi", class_name="Angel", level=2, hp_cur=38, hp_max=38,
            mv_cur=210, mv_max=210, room_vnum=1729, room_title="Training Room",
            room_area="Hobgoblin Keep",
        )
        self.db.upsert_command_registry(command_name="where", help_verified=True)
        clock = lambda: self.now[0]
        gate = CommandGate(self.db, transport, clock=clock)
        survival = SurvivalPlanner(self.db, gate, clock=clock)
        catalogue = CatalogueManager(self.db, gate, survival, clock=clock)
        self.boot = BootstrapManager(
            self.db, gate, WorldMapper(self.db, gate, clock=clock),
            EquipmentManager(self.db, gate, survival, catalogue=catalogue, clock=clock),
            SkillsManager(self.db, gate, survival), survival, clock=clock,
            report_path=str(Path(self._tmp.name) / "report.txt"),
        )

    def tearDown(self) -> None:
        self.db.close()
        self._tmp.cleanup()

    def test_training_room_start_walks_to_the_chest_room(self) -> None:
        result = asyncio.run(self.boot._step_route_to_chest())
        self.assertEqual(result["status"], "done", result)
        self.assertEqual(self.vnum, 1731)
        self.assertEqual(
            [c for c in self.sent if c not in ("look", "where")],
            ["east", "northeast"],
        )

    def test_skipped_chest_step_is_not_returned_again(self) -> None:
        self.db.upsert_bootstrap_step("starter_guide", "done", reason="x")
        self.db.upsert_bootstrap_step("route_to_chest", "failed", reason="route_mismatch")
        self.db.set_kv("bootstrap_route_failed_room", self.db.get_character_state().get("room_key"))
        self.db.upsert_bootstrap_step("starter_chest", "skipped", reason="skipped:route_to_chest_failed")
        self.assertNotEqual(self.boot.next_pending_step(), "starter_chest")

    def test_failed_route_is_retried_after_the_character_moves(self) -> None:
        self.db.upsert_bootstrap_step("starter_guide", "done", reason="x")
        self.db.upsert_bootstrap_step("route_to_chest", "failed", reason="route_mismatch")
        self.db.set_kv("bootstrap_route_failed_room", "old-room")
        self.db.update_character_vitals(room_key="new-room")
        self.assertEqual(self.boot.next_pending_step(), "route_to_chest")


if __name__ == "__main__":
    unittest.main()
