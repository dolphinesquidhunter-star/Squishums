"""Different information commands must not suppress each other."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from dod_bot_pkg.db import BotDatabase
from dod_bot_pkg.live_intelligence import LiveIntelligenceEngine


class RedundancyFamilyTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db = BotDatabase(str(Path(self._tmp.name) / "t.db"))
        self.engine = LiveIntelligenceEngine(self.db, clock=lambda: 100.0)

    def tearDown(self) -> None:
        self.db.close()
        self._tmp.cleanup()

    def _send(self, command: str) -> bool:
        state = self.engine.snapshot_state()
        blocked = self.engine.evaluate_command_redundancy(command).redundant
        if not blocked:
            self.engine.record_command_trace(
                command=command, cooldown_key=command, outcome="ok",
                lines=[command], pre_state=state, post_state=state,
            )
        return not blocked

    def test_time_does_not_suppress_weather(self) -> None:
        self.assertTrue(self._send("time"))
        self.assertTrue(self._send("weather"))
        self.assertFalse(self._send("time"))

    def test_equipment_does_not_suppress_inventory(self) -> None:
        self.assertTrue(self._send("equipment"))
        self.assertTrue(self._send("equipment"))
        self.assertTrue(self._send("inventory"))
        self.assertFalse(self._send("equipment"))


if __name__ == "__main__":
    unittest.main()
