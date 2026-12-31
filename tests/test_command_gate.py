import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from dod_bot_pkg.command_gate import (
    CommandGate,
    FailedActionError,
    SpamLockoutError,
)
from dod_bot_pkg.db import BotDatabase


class FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class TestCommandGate(unittest.IsolatedAsyncioTestCase):
    async def test_max_3_repeats_per_30s_and_state_change_reset(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = BotDatabase(os.path.join(tmp, "gate.db"))
            db.update_character_vitals(room_vnum=1716, hp_cur=41, resource_cur=58, inventory_count=2, last_prompt="p1")
            clock = FakeClock()
            sent: list[str] = []

            async def transport(cmd: str) -> list[str]:
                sent.append(cmd)
                return ["You do not have that item."]

            gate = CommandGate(db, transport, clock=clock)

            # First 3 attempts allowed (respect_cooldown=False simulates caller retrying raw command)
            for _ in range(3):
                res = await gate.send("eat bread", respect_cooldown=False)
                self.assertEqual(res.outcome, "failed")

            # 4th identical attempt within 30s with unchanged fingerprint MUST raise FailedActionError
            with self.assertRaises(FailedActionError):
                await gate.send("eat bread", respect_cooldown=False)
            self.assertEqual(len(sent), 3)

            # Changing state fingerprint (e.g. inventory count changes) re-allows the command!
            db.update_character_vitals(inventory_count=3)
            res4 = await gate.send("eat bread", respect_cooldown=False)
            self.assertEqual(res4.outcome, "failed")
            self.assertEqual(len(sent), 4)
            db.close()

    async def test_escalating_cooldowns_and_spam_lockout(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = BotDatabase(os.path.join(tmp, "gate2.db"))
            clock = FakeClock()
            responses = [
                ["You failed."],
                ["Nothing happens."],
                ["Huh?"],
                ["You have entered the same command more than 20 consecutive times."],
            ]

            async def transport(cmd: str) -> list[str]:
                return responses.pop(0)

            gate = CommandGate(db, transport, clock=clock)

            # Fail 1 -> 30s cooldown
            r1 = await gate.send("search")
            self.assertEqual(r1.cooldown_seconds, 30.0)
            with self.assertRaises(FailedActionError):
                await gate.send("search")

            # Advance 31s -> Fail 2 -> 120s cooldown
            clock.advance(31.0)
            r2 = await gate.send("search")
            self.assertEqual(r2.cooldown_seconds, 120.0)

            # Advance 121s -> Fail 3 -> 600s cooldown
            clock.advance(121.0)
            r3 = await gate.send("search")
            self.assertEqual(r3.cooldown_seconds, 600.0)

            # Advance 601s -> Spam warning triggers CRITICAL + 5-minute lockout on ALL commands
            clock.advance(601.0)
            with self.assertRaises(SpamLockoutError):
                await gate.send("search")
            with self.assertRaises(SpamLockoutError):
                await gate.send("look")
            clock.advance(301.0)
            # After 5 minutes lockout expires
            responses.append(["A quiet square."])
            r_ok = await gate.send("look")
            self.assertEqual(r_ok.outcome, "ok")
            db.close()

    async def test_empty_transport_capture_is_unconfirmed_and_same_state_retry_is_blocked(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = BotDatabase(os.path.join(tmp, "gate-empty.db"))
            db.update_character_vitals(char_name="Ayla", class_name="Cleric", room_vnum=1716, hp_cur=41)
            sent: list[str] = []

            async def transport(cmd: str) -> list[str]:
                sent.append(cmd)
                return ["", "   "]

            gate = CommandGate(db, transport)
            with self.assertRaises(FailedActionError):
                await gate.send("cast 'cure serious'", respect_cooldown=False)
            # A fresh gate instance must still refuse the blind retry after restart.
            restarted_gate = CommandGate(db, transport)
            with self.assertRaises(FailedActionError):
                await restarted_gate.send("cast 'cure serious'", respect_cooldown=False)
            self.assertEqual(sent, ["cast 'cure serious'"])
            outcomes = [row["outcome"] for row in db.conn.execute(
                "SELECT outcome FROM command_log ORDER BY id"
            ).fetchall()]
            self.assertEqual(outcomes, ["unconfirmed", "blocked_unconfirmed_repeat"])
            db.close()

    async def test_unconfirmed_guard_survives_unrelated_state_changes_until_reconciled(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = BotDatabase(os.path.join(tmp, "gate-reconcile.db"))
            db.update_character_vitals(
                char_name="Ayla", class_name="Cleric", room_vnum=1716,
                hp_cur=41, hp_max=100, inventory_count=2,
                last_prompt="[41/100hp Room:<#1716>]",
            )
            sent: list[str] = []

            async def transport(cmd: str) -> list[str]:
                sent.append(cmd)
                if len(sent) == 1:
                    return ["", "   "]
                return ["You buy bread for 1 copper."]

            gate = CommandGate(db, transport)
            with self.assertRaises(FailedActionError):
                await gate.send("buy bread", respect_cooldown=False)

            # An unrelated HP tick and prompt refresh must not clear a purchase
            # whose inventory/currency outcome has not been reconciled.
            db.update_character_vitals(
                hp_cur=40,
                last_prompt="[40/100hp Room:<#1716>]",
            )
            restarted_gate = CommandGate(db, transport)
            with self.assertRaises(FailedActionError):
                await restarted_gate.send("buy bread", respect_cooldown=False)
            self.assertEqual(sent, ["buy bread"])

            # A remort/class switch for the same character must not create a fresh
            # unconfirmed-command namespace and permit a duplicate dispatch.
            db.update_character_vitals(class_name="Mage")
            remorted_gate = CommandGate(db, transport)
            with self.assertRaises(FailedActionError):
                await remorted_gate.send("buy bread", respect_cooldown=False)
            self.assertEqual(sent, ["buy bread"])

            with self.assertRaises(ValueError):
                restarted_gate.resolve_unconfirmed_command_as_not_executed(
                    "buy bread", evidence=" "
                )
            self.assertTrue(
                restarted_gate.resolve_unconfirmed_command_as_not_executed(
                    "buy bread",
                    evidence="Fresh inventory and score show no bread and unchanged currency.",
                )
            )
            result = await restarted_gate.send("buy bread", respect_cooldown=False)
            self.assertEqual(result.outcome, "ok")
            self.assertEqual(sent, ["buy bread", "buy bread"])
            db.close()

    async def test_unconfirmed_guard_normalizes_quoted_and_unquoted_commands(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = BotDatabase(os.path.join(tmp, "gate-command-normalize.db"))
            db.update_character_vitals(char_name="Ayla", class_name="Cleric")
            sent: list[str] = []

            async def transport(cmd: str) -> list[str]:
                sent.append(cmd)
                return []

            gate = CommandGate(db, transport)
            with self.assertRaises(FailedActionError):
                await gate.send("buy 'bread'", respect_cooldown=False)

            restarted_gate = CommandGate(db, transport)
            with self.assertRaises(FailedActionError):
                await restarted_gate.send("buy bread", respect_cooldown=False)
            self.assertEqual(sent, ["buy 'bread'"])
            self.assertTrue(
                restarted_gate.resolve_unconfirmed_command_as_not_executed(
                    "buy bread",
                    evidence="Fresh inventory and score prove bread was not purchased.",
                )
            )
            db.close()

    async def test_unassigned_pending_guard_survives_identity_resolution(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = BotDatabase(os.path.join(tmp, "gate-unassigned.db"))
            sent: list[str] = []

            async def transport(cmd: str) -> list[str]:
                sent.append(cmd)
                return []

            gate = CommandGate(db, transport)
            with self.assertRaises(FailedActionError):
                await gate.send("buy bread", respect_cooldown=False)

            # Identity may only become available after login/score parsing. The
            # unresolved command must remain blocked once the character is named.
            db.update_character_vitals(char_name="Ayla", class_name="Cleric")
            resolved_gate = CommandGate(db, transport)
            with self.assertRaises(FailedActionError):
                await resolved_gate.send("buy bread", respect_cooldown=False)
            self.assertEqual(sent, ["buy bread"])
            db.close()

    async def test_unconfirmed_guard_is_isolated_between_characters(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = BotDatabase(os.path.join(tmp, "gate-character.db"))
            db.update_character_vitals(char_name="Ayla", class_name="Cleric", room_vnum=1716, hp_cur=41)
            sent: list[str] = []

            async def transport(cmd: str) -> list[str]:
                sent.append(cmd)
                return []

            gate = CommandGate(db, transport)
            with self.assertRaises(FailedActionError):
                await gate.send("cast heal", respect_cooldown=False)
            db.update_character_vitals(char_name="Beryl", class_name="Ranger")
            with self.assertRaises(FailedActionError):
                await gate.send("cast heal", respect_cooldown=False)
            self.assertEqual(sent, ["cast heal", "cast heal"])

            db.update_character_vitals(char_name="Ayla", class_name="Cleric")
            with self.assertRaises(FailedActionError):
                await gate.send("cast heal", respect_cooldown=False)
            self.assertEqual(sent, ["cast heal", "cast heal"])
            db.close()

    async def test_transport_exception_is_not_reported_as_success(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = BotDatabase(os.path.join(tmp, "gate-exception.db"))
            db.update_character_vitals(char_name="Ayla", class_name="Cleric", room_vnum=1716, hp_cur=41)
            sent: list[str] = []

            async def transport(cmd: str) -> list[str]:
                sent.append(cmd)
                raise RuntimeError("socket closed after dispatch")

            gate = CommandGate(db, transport)
            with self.assertRaises(FailedActionError):
                await gate.send("buy bread", respect_cooldown=False)
            restarted_gate = CommandGate(db, transport)
            with self.assertRaises(FailedActionError):
                await restarted_gate.send("buy bread", respect_cooldown=False)
            self.assertEqual(sent, ["buy bread"])
            outcomes = [row["outcome"] for row in db.conn.execute(
                "SELECT outcome FROM command_log ORDER BY id"
            ).fetchall()]
            self.assertEqual(outcomes, ["unconfirmed", "blocked_unconfirmed_repeat"])
            db.close()

    async def test_refused_move_blocks_exit_and_never_retries(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = BotDatabase(os.path.join(tmp, "gate3.db"))
            room_key = db.upsert_room(1716, "Temple Square", "Midgaard")
            db.upsert_room_exit(room_key, "north")
            db.update_character_vitals(room_vnum=1716, room_key=room_key)

            sent: list[str] = []

            async def transport(cmd: str) -> list[str]:
                sent.append(cmd)
                return ["Alas, you cannot go that way."]

            gate = CommandGate(db, transport)
            res = await gate.send("north")
            self.assertEqual(res.outcome, "refused_move")
            self.assertEqual(len(sent), 1)

            # 2nd attempt to go north from same room is blocked BEFORE hitting transport
            with self.assertRaises(FailedActionError):
                await gate.send("north")
            self.assertEqual(len(sent), 1)

            rows = db.conn.execute("SELECT outcome FROM command_log ORDER BY id ASC").fetchall()
            self.assertEqual([r["outcome"] for r in rows], ["refused_move", "refused_move"])
            db.close()


if __name__ == "__main__":
    unittest.main()
