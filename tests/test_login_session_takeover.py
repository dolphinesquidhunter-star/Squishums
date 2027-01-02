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
            self.assertEqual(login.state, LoginState.ENTERING_WORLD)
            prompt_result = asyncio.run(
                handler("[BOT|100/100hp 100/100m 0/0bp 100/100mv 0 1000/5000 dusk] >")
            )
            prompt_state = login.state
            prompt_event_set = login._logged_in_event.is_set()
            db.close()
        self.assertEqual(result["action"], "session_takeover")
        self.assertEqual(prompt_result["action"], "login_complete")
        self.assertEqual(prompt_state, LoginState.LOGGED_IN)
        self.assertTrue(prompt_event_set)
        self.assertEqual(halts, [])


if __name__ == "__main__":
    unittest.main()
