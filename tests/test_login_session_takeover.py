"""Live run 53084326457: the takeover notice must not engage the kill switch."""

import asyncio
import tempfile
import unittest
from pathlib import Path

from dod_bot_pkg.db import BotDatabase
from dod_bot_pkg.login import LoginManager, LoginState


class SessionTakeoverTests(unittest.TestCase):
    def test_takeover_notice_continues_the_login(self) -> None:
        halts: list[str] = []
        with tempfile.TemporaryDirectory() as tmp:
            db = BotDatabase(str(Path(tmp) / "t.db"))
            login = LoginManager(db, None, lambda: None, on_halt_and_report=halts.append,
                                 initially_logged_in=False)
            login.state = LoginState.MOTD_INFO
            line = "Already playing... Kicking off old connection."
            handler = login.process_line
            result = asyncio.run(handler(line))
            db.close()
        self.assertEqual(result["action"], "session_takeover")
        self.assertEqual(halts, [])


if __name__ == "__main__":
    unittest.main()
