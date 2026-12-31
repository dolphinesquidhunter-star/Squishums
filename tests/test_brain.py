import asyncio
import tempfile
import unittest
from pathlib import Path

from dod_bot_pkg.brain import BotBrain
from dod_bot_pkg.config import BotConfig


class FakeClock:
    def __init__(self, t: float = 100.0) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t

    def advance(self, sec: float) -> None:
        self.t += sec


class TestBotBrain(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.clock = FakeClock()
        self.cfg = BotConfig(
            db_path=str(Path(self.tmp.name) / "brain.db"),
            profiles_path=str(Path(self.tmp.name) / "missing_profiles.json"),
            non_combat_min_delay=0.0,
            non_combat_max_delay=0.0,
            trusted_players=("AllyOne",),
        )
        self.brain = BotBrain(self.cfg, clock=self.clock)

    def tearDown(self) -> None:
        self.brain.db.close()
        self.tmp.cleanup()

    def test_character_session_switch_fails_closed_when_snapshot_save_fails(self) -> None:
        from types import SimpleNamespace

        previous_session = self.brain.session
        previous_parser = self.brain.parser

        def fail_snapshot(_name: str):
            raise RuntimeError("snapshot database unavailable")

        self.brain.db.switch_active_character_snapshot = fail_snapshot  # type: ignore[method-assign]
        next_session = SimpleNamespace(
            profile=SimpleNamespace(name="NextCharacter"),
            trusted_players=(),
        )
        with self.assertRaisesRegex(RuntimeError, "snapshot database unavailable"):
            self.brain.use_character_session(next_session)

        self.assertIs(self.brain.session, previous_session)
        self.assertIs(self.brain.parser, previous_parser)

    def test_character_session_switch_rejects_missing_profile_name(self) -> None:
        from types import SimpleNamespace

        previous_session = self.brain.session
        next_session = SimpleNamespace(
            profile=SimpleNamespace(name="   "),
            trusted_players=(),
        )
        with self.assertRaisesRegex(ValueError, "non-empty profile name"):
            self.brain.use_character_session(next_session)
        self.assertIs(self.brain.session, previous_session)

    def test_rule7_trusted_follow_no_pvp_no_public_chat(self) -> None:
        self.assertTrue(self.brain.can_follow_player("AllyOne"))
        self.assertFalse(self.brain.can_follow_player("RandomStranger"))
        self.assertFalse(self.brain.can_attack_target("OtherPlayer", is_player=True))
        self.assertTrue(self.brain.can_attack_target("a bog rat", is_player=False))
        self.assertFalse(self.brain.should_answer_public_chat("gossip", "AllyOne"))
        self.assertFalse(self.brain.should_answer_public_chat("chat", "RandomStranger"))
        self.assertFalse(self.brain.should_answer_public_chat("tell", "AllyOne"))

    def test_death_starts_15min_corpse_timer_and_flags_room_dangerous(self) -> None:
        self.brain.db.upsert_room(333, "Dark Pit", "Abyss")
        self.brain.db.update_character_vitals(
            room_vnum=333, room_key="333::Dark Pit::Abyss", hp_cur=10, hp_max=100
        )
        self.brain.on_incoming_line("You have been KILLED!!", "You have been KILLED!!")
        rem = self.brain.survival.corpse_time_remaining()
        self.assertIsNotNone(rem)
        self.assertAlmostEqual(rem, 900.0, places=1)
        room = self.brain.db.get_room("333::Dark Pit::Abyss")
        self.assertEqual(room["dangerous"], 1)

    def test_kill_switch_blocks_command_gate(self) -> None:
        self.brain.kill_switch_active = True
        with self.assertRaises(Exception):
            asyncio.run(self.brain.gate.send("look"))

    def test_reconnect_reconciles_full_character_state_and_reports_partial_failures(self) -> None:
        from dod_bot_pkg.command_gate import CommandGate

        sent: list[str] = []
        fail_inventory = False

        async def fake_transport(cmd: str) -> list[str]:
            sent.append(cmd)
            if cmd == "score":
                return [
                    "Score for Kira the Mage, level 14",
                    "Hp: 110/110   Mana: 180/180   Move: 120/120",
                ]
            if cmd == "equipment":
                return [
                    "You are using:",
                    "<wielded>           a bronze dagger",
                ]
            if cmd == "inventory":
                if fail_inventory:
                    return []
                return [
                    "You are carrying:",
                    "     a healing potion",
                ]
            if cmd == "look":
                return [
                    "Temple Square",
                    "You stand at the center of town.",
                    "[110/110hp 180/180m 120/120mv Room: <#100> ] >",
                    "Exits: north.",
                ]
            if cmd == "affects":
                return ["You are affected by: armor."]
            return []

        gate = CommandGate(
            self.brain.db,
            fake_transport,
            is_stopped=lambda: self.brain.kill_switch_active,
            clock=self.clock,
        )
        self.brain.gate = gate
        self.brain.supplies.gate = gate
        self.brain.equipment.gate = gate
        self.brain.mapper.gate = gate
        self.brain.combat.gate = gate
        self.brain.kill_switch_active = False

        from dod_bot_pkg.login import LoginState

        async def fake_ensure_login() -> bool:
            self.brain.login.state = LoginState.LOGGED_IN
            return True

        self.brain.login.ensure_logged_in = fake_ensure_login  # type: ignore[method-assign]

        # Complete reconnect sync
        status_ok = asyncio.run(self.brain._reconnect_and_sync_affects())
        self.assertTrue(status_ok["complete"])
        self.assertFalse(status_ok["partial"])
        self.assertEqual(status_ok["failed_steps"], [])
        for cmd in ("score", "equipment", "inventory", "look", "affects"):
            self.assertIn(cmd, sent)
        st = self.brain.db.get_character_state()
        self.assertEqual(st["char_name"], "Kira")
        self.assertEqual(st["hp_max"], 110)

        # Partial failure: inventory returns empty -> must NOT claim complete sync
        sent.clear()
        fail_inventory = True
        status_partial = asyncio.run(self.brain._reconnect_and_sync_affects())
        self.assertFalse(status_partial["complete"])
        self.assertTrue(status_partial["partial"])
        self.assertIn("inventory", status_partial["failed_steps"])
        saved = self.brain.db.get_kv("last_reconnect_sync")
        self.assertFalse(saved["complete"])
        self.assertIn("inventory", saved["failed_steps"])

    def test_help_text_and_command_output_do_not_contaminate_combat_feed(self) -> None:
        from dod_bot_pkg.brain import _PendingCapture
        from dod_bot_pkg.parser import ParsedEvent

        self.brain.db.upsert_room(500, "Library", "Town")
        self.brain.db.update_character_vitals(
            room_vnum=500,
            room_key="500::Library::Town",
            hp_cur=100,
            hp_max=100,
            in_combat=0,
        )

        # Direct help_text & command_output events must never invoke combat.feed_line
        feed_calls: list[str] = []
        orig_feed = self.brain.combat.feed_line

        def spy_feed(raw_ansi: str, is_prompt_hint: bool = False):
            feed_calls.append(raw_ansi)
            return orig_feed(raw_ansi, is_prompt_hint=is_prompt_hint)

        self.brain.combat.feed_line = spy_feed  # type: ignore[method-assign]

        self.brain.process_parsed_event(
            ParsedEvent(kind="help_text", plain="You have been KILLED!!", raw_ansi="You have been KILLED!!")
        )
        self.brain.process_parsed_event(
            ParsedEvent(kind="command_output", plain="You have been KILLED!!", raw_ansi="You have been KILLED!!")
        )
        self.assertEqual(feed_calls, [])
        self.assertIsNone(self.brain.survival.corpse_time_remaining())

        # Lines captured under `help death` must classify as help_text and never trigger death or fight
        self.brain._pending_capture = _PendingCapture(command="help death", send_ts=self.clock())
        for help_line in (
            "DEATH",
            "When You have been KILLED!! your corpse remains behind.",
            "Type flee to attempt escape: You flee from combat!",
            "Defeating mobs grants XP: You receive 500 experience points.",
            "Example: Goblin is DEAD!!",
        ):
            self.brain.on_incoming_line(help_line, help_line, False)
        self.brain._pending_capture = None

        self.assertEqual(feed_calls, [])
        self.assertIsNone(self.brain.combat.active_fight)
        self.assertIsNone(self.brain.survival.corpse_time_remaining())
        self.assertEqual(
            self.brain.db.conn.execute("SELECT COUNT(*) AS c FROM combat_events").fetchone()["c"],
            0,
        )

        # Query captures like `quests` must not confuse prose ("Your quest is complete.") for combat
        self.brain._pending_capture = _PendingCapture(command="quests", send_ts=self.clock())
        self.brain.on_incoming_line("Your quest is complete.", "Your quest is complete.", False)
        self.brain._pending_capture = None
        self.assertEqual(feed_calls, [])
        self.assertIsNone(self.brain.combat.active_fight)

        # Genuine combat line + prompt still flows normally into combat engine
        self.brain.on_incoming_line("A cave rat bites you!", "A cave rat bites you!", False)
        self.assertGreaterEqual(len(feed_calls), 1)
        self.assertEqual(
            self.brain.db.conn.execute("SELECT COUNT(*) AS c FROM combat_events").fetchone()["c"],
            1,
        )

    def test_startup_and_reconnect_sync_and_persist_practice_percentages(self) -> None:
        from dod_bot_pkg.command_gate import CommandGate
        from dod_bot_pkg.login import LoginState

        self.brain.db.upsert_skill("Cleric", "Spell", 1, "cure light", 95)
        self.brain.db.upsert_skill("Cleric", "Spell", 2, "armor", 95)

        practice_phase = {"pct_armor": 0, "pct_cure": 40, "pts": 2}
        sent: list[str] = []

        async def transport(cmd: str) -> list[str]:
            sent.append(cmd)
            low = cmd.strip().lower()
            if low == "score":
                return [
                    "Name : Loriska   Class : Cleric   Race : Human",
                    "Level : 3       Alignment : Good (350)",
                    "Hitpoints : 41 of 41   Mana : 129 of 129   Move : 220 of 220",
                ]
            if low == "equipment":
                return ["You are using:", "<wielded> a wooden mace"]
            if low == "inventory":
                return ["You are carrying:", "  Nothing."]
            if low == "look":
                return ["Temple Square", "A marble plaza.", "[Exits: north]"]
            if low == "affects":
                return ["You have no affects."]
            if low == "help cleric":
                return ["Cleric spells."]
            if low == "areas":
                return ["Minex | Temple of Knat | 3 | 1 - 5 |"]
            if low == "practice":
                return [
                    f"cure light           {practice_phase['pct_cure']}%   armor                {practice_phase['pct_armor']}%",
                    f"You have {practice_phase['pts']} practice points left.",
                ]
            return ["Ok."]

        gate = CommandGate(
            self.brain.db,
            transport,
            is_stopped=lambda: self.brain.kill_switch_active,
            clock=self.clock,
        )
        self.brain.gate = gate
        self.brain.supplies.gate = gate
        self.brain.equipment.gate = gate
        self.brain.mapper.gate = gate
        self.brain.combat.gate = gate
        self.brain.skills.gate = gate
        self.brain.prompt_manager.gate = gate
        self.brain.crawler.gate = gate
        self.brain.orchestrator.gate = gate
        self.brain.db.update_character_vitals(prompt_verified=1)
        self.brain.prompt_manager.apply_verified_bot_config = lambda: asyncio.sleep(0, result=[])  # type: ignore[method-assign]
        self.brain.orchestrator.run_loop = lambda: asyncio.sleep(0)  # type: ignore[method-assign]
        self.brain.orchestrator.start_background_tasks = lambda: None  # type: ignore[method-assign]
        self.brain.login.state = LoginState.LOGGED_IN
        self.brain.kill_switch_active = False

        asyncio.run(self.brain._startup_sequence())
        self.assertIn("practice", sent)
        self.assertTrue(self.brain.db.character_has_usable_skill("Cleric", "cure light", 3, char_name="Loriska"))
        self.assertFalse(self.brain.db.character_has_usable_skill("Cleric", "armor", 3, char_name="Loriska"))

        # Re-open persisted DB and verify reconnect re-checks and updates practice percentages
        self.brain.db.close()
        brain2 = BotBrain(self.cfg, clock=self.clock)
        try:
            self.assertTrue(brain2.db.character_has_usable_skill("Cleric", "cure light", 3, char_name="Loriska"))
            self.assertFalse(brain2.db.character_has_usable_skill("Cleric", "armor", 3, char_name="Loriska"))

            practice_phase["pct_armor"] = 35
            practice_phase["pts"] = 1
            gate2 = CommandGate(brain2.db, transport, is_stopped=lambda: brain2.kill_switch_active, clock=self.clock)
            brain2.gate = gate2
            brain2.supplies.gate = gate2
            brain2.equipment.gate = gate2
            brain2.mapper.gate = gate2
            brain2.combat.gate = gate2
            brain2.skills.gate = gate2
            brain2.kill_switch_active = False

            async def fake_login() -> bool:
                brain2.login.state = LoginState.LOGGED_IN
                return True

            brain2.login.ensure_logged_in = fake_login  # type: ignore[method-assign]
            sync_res = asyncio.run(brain2._reconnect_and_sync_affects())
            self.assertTrue(sync_res["complete"])
            self.assertTrue(sync_res["practice_sync"]["synced"])
            self.assertTrue(brain2.db.character_has_usable_skill("Cleric", "armor", 3, char_name="Loriska"))
            self.assertEqual(brain2.db.get_character_skill_pct("Loriska", "Cleric", "armor"), 35)
        finally:
            brain2.db.close()
            # Keep outer tearDown happy
            self.brain.db = BotBrain(self.cfg, clock=self.clock).db


if __name__ == "__main__":
    unittest.main()
