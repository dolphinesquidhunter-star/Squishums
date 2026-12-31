from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path

from dod_bot_pkg.command_gate import CommandGate
from dod_bot_pkg.db import BotDatabase
from dod_bot_pkg.quests import QuestManager
from dod_bot_pkg.survival import SurvivalPlanner


class QuestConfirmationGuardTests(unittest.TestCase):
    def _run(self, response: str) -> dict:
        td = tempfile.TemporaryDirectory()
        db = BotDatabase(Path(td.name) / "quest.db")

        async def transport(cmd: str) -> list[str]:
            return [response]

        gate = CommandGate(db, transport)
        manager = QuestManager(db, gate, SurvivalPlanner(db, gate))
        manager._quest_help_rules = {"commands": ["quest complete"]}

        async def no_help_read() -> None:
            return None

        manager.ensure_quest_help_read = no_help_read
        result = asyncio.run(manager.complete_questmaster_quest())
        db.close()
        td.cleanup()
        return result

    def test_bare_reward_or_points_mention_does_not_confirm_completion(self) -> None:
        result = self._run("The quest points reward will be granted after your assignment is reviewed.")
        self.assertFalse(result["completed"])

    def test_questmaster_completion_does_not_complete_unrelated_clerk_quest(self) -> None:
        td = tempfile.TemporaryDirectory()
        db = BotDatabase(Path(td.name) / "quest.db")
        db.upsert_quest_record(
            "clerk assignment", "find a token", status="in_progress",
            objective_type="fetch_item", target_item="a token", source_type="clerk",
        )

        async def transport(cmd: str) -> list[str]:
            return ["Congratulations! You receive 25 quest points."]

        gate = CommandGate(db, transport)
        manager = QuestManager(db, gate, SurvivalPlanner(db, gate))
        manager._quest_help_rules = {"commands": ["quest complete"]}

        async def no_help_read() -> None:
            return None

        manager.ensure_quest_help_read = no_help_read
        result = asyncio.run(manager.complete_questmaster_quest())
        self.assertTrue(result["completed"])
        self.assertIsNone(result["quest"])
        self.assertEqual(db.get_quest("clerk assignment")["status"], "in_progress")
        db.close()
        td.cleanup()

    def test_explicit_reward_receipt_confirms_completion(self) -> None:
        result = self._run("Congratulations! You receive 25 quest points.")
        self.assertTrue(result["completed"])


if __name__ == "__main__":
    unittest.main()
