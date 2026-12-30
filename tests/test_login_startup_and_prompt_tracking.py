"""Failing-first regression tests for login banners, login serialization,
placeholder profile guard, startup inspection, BOT/BOTF prompt resources,
and live combat prompt forwarding.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from dod_bot_pkg.brain import BotBrain
from dod_bot_pkg.command_gate import CommandGate
from dod_bot_pkg.config import (
    ActiveCharacterSession,
    BotConfig,
    CharacterCredentials,
    CharacterProfile,
)
from dod_bot_pkg.db import BotDatabase
from dod_bot_pkg.login import LoginManager, LoginState
from dod_bot_pkg.parser import StreamParser


class FakeClock:
    def __init__(self, t: float = 1000.0) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t

    def advance(self, sec: float) -> None:
        self.t += sec


class TestLoginStartupAndPromptTracking(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.clock = FakeClock()
        self.db_path = str(Path(self.tmp.name) / "test.db")
        self.db = BotDatabase(self.db_path)

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def test_pre_login_banner_and_ascii_art_ignored_in_wait_name_and_wait_password(self) -> None:
        sent: list[str] = []
        halts: list[str] = []

        async def transport(cmd: str) -> list[str]:
            sent.append(cmd)
            return []

        gate = CommandGate(self.db, transport, clock=self.clock)
        sess = ActiveCharacterSession(
            profile=CharacterProfile(profile_id="kael", name="Kael", class_name="Psionicist"),
            credentials=CharacterCredentials("Kael", "secret99"),
            trusted_players=frozenset(),
        )
        lm = LoginManager(
            self.db,
            gate,
            lambda: sess,
            on_halt_and_report=halts.append,
            initially_logged_in=False,
        )
        lm.prepare_for_login()
        self.assertEqual(lm.state, LoginState.WAIT_NAME)

        # FAKE_MUD_FIXTURE: Pre-login ASCII art + welcome banner lines
        banner_lines = [
            "   ____                        __   ____                 _          ",
            "  / __ \\____ __      ______   / /_ / __ \\___  ____ ___  (_)________ ",
            "Welcome to Dawn of Demise (Test Banner)",
            "",
            "Original DikuMUD / MERC / SMAUG credits",
        ]
        for b_line in banner_lines:
            res = asyncio.run(lm.process_line(b_line))
            self.assertNotEqual(res.get("action"), "aborted_unknown_screen", f"Aborted on banner: {b_line}")
            self.assertEqual(lm.state, LoginState.WAIT_NAME)

        self.assertEqual(halts, [])

        # Name prompt -> WAIT_PASSWORD; banner/notice line in WAIT_PASSWORD also ignored
        res_name = asyncio.run(lm.process_line("Enter your character's name or type NEW:"))
        self.assertEqual(res_name["action"], "sent_name")
        self.assertEqual(lm.state, LoginState.WAIT_PASSWORD)

        res_pw_banner = asyncio.run(lm.process_line("Account found. Preparing secure login..."))
        self.assertNotEqual(res_pw_banner.get("action"), "aborted_unknown_screen")
        self.assertEqual(lm.state, LoginState.WAIT_PASSWORD)

        res_pw = asyncio.run(lm.process_line("Password:"))
        self.assertEqual(res_pw["action"], "sent_password")
        self.assertEqual(lm.state, LoginState.MOTD_INFO)
        self.assertEqual(sent, ["kael", "secret99"])

        # Explicit failure/new-char screens MUST still abort immediately
        for bad_line in (
            "That character is already playing.",
            "Wrong password.",
            "Create a new character?",
        ):
            lm_bad = LoginManager(
                self.db,
                gate,
                lambda: sess,
                on_halt_and_report=halts.append,
                initially_logged_in=False,
            )
            lm_bad.prepare_for_login()
            res_bad = asyncio.run(lm_bad.process_line(bad_line))
            self.assertEqual(res_bad["action"], "aborted_unknown_screen", bad_line)
            self.assertEqual(lm_bad.state, LoginState.ERROR_UNKNOWN_SCREEN, bad_line)

    def test_serialized_login_line_processing_order_in_brain(self) -> None:
        profiles_path = Path(self.tmp.name) / "dod_profiles.json"
        creds_path = Path(self.tmp.name) / "dod_local_credentials.json"
        profiles_path.write_text(
            json.dumps(
                {
                    "active_character": "lyra",
                    "credentials_file": str(creds_path),
                    "profiles": {"lyra": {"name": "Lyra", "race": "Elf", "class_name": "Mage"}},
                }
            ),
            encoding="utf-8",
        )
        creds_path.write_text(
            json.dumps({"characters": {"lyra": {"account_or_name": "Lyra", "password": "pw123"}}}),
            encoding="utf-8",
        )
        cfg = BotConfig(
            db_path=str(Path(self.tmp.name) / "serial_login.db"),
            profiles_path=str(profiles_path),
            credentials_path=str(creds_path),
            non_combat_min_delay=0.0,
            non_combat_max_delay=0.0,
        )
        brain = BotBrain(cfg, clock=self.clock)
        try:
            sent_cmds: list[str] = []
            concurrent_calls = 0
            max_concurrent_calls = 0
            orig_process = brain.login.process_line

            async def wrapped_process(line: str) -> dict[str, Any]:
                nonlocal concurrent_calls, max_concurrent_calls
                concurrent_calls += 1
                max_concurrent_calls = max(max_concurrent_calls, concurrent_calls)
                try:
                    await asyncio.sleep(0.01)
                    return await orig_process(line)
                finally:
                    concurrent_calls -= 1

            brain.login.process_line = wrapped_process  # type: ignore[method-assign]

            class SlowWriter:
                def is_closing(self) -> bool:
                    return False

                def write(self, data: bytes) -> None:
                    msg = json.loads(data.decode("utf-8"))
                    if "cmd" in msg:
                        sent_cmds.append(msg["cmd"])
                    if brain._pending_capture is not None:
                        brain._pending_capture.done.set()

                async def drain(self) -> None:
                    await asyncio.sleep(0.005)

            brain.writer = SlowWriter()  # type: ignore[assignment]
            brain.kill_switch_active = False
            brain.login.state = LoginState.WAIT_NAME
            brain.login._logged_in_event.clear()

            async def burst() -> None:
                # Fire all login lines in one synchronous tick to stress concurrency
                for ln in (
                    "=== WELCOME TO DAWN OF DEMISE ===",
                    "Enter your character's name or type NEW:",
                    "Password:",
                    "Welcome back!",
                    "Press [ENTER]",
                    "[BOT|90/90hp 40/40m 0/0bp 100/100mv 0 10/100 Day Room:<#1716> ] >",
                ):
                    brain.on_incoming_line(ln, ln, is_prompt_hint=ln.startswith("[BOT|"))
                # Poll for the serialized queue to drain instead of relying on a
                # fixed short sleep that flakes under a loaded full-suite runner.
                deadline = asyncio.get_running_loop().time() + 3.0
                while asyncio.get_running_loop().time() < deadline:
                    if len(sent_cmds) >= 3 and brain.login.is_logged_in:
                        break
                    await asyncio.sleep(0.01)

            asyncio.run(burst())
            self.assertEqual(max_concurrent_calls, 1)
            self.assertEqual(sent_cmds, ["lyra", "pw123", ""])
            self.assertTrue(brain.login.is_logged_in)
        finally:
            brain.db.close()

    def test_placeholder_profile_does_not_overwrite_live_character_and_startup_inspects_state(self) -> None:
        # 1) Pre-populated DB with live character must NOT be overwritten by ExampleChar/Warrior
        profiles_path = Path(self.tmp.name) / "dod_profiles.json"
        profiles_path.write_text(
            json.dumps(
                {
                    "active_character": "example_char",
                    "credentials_file": "missing_creds.json",
                    "profiles": {
                        "example_char": {
                            "name": "ExampleChar",
                            "race": "Human",
                            "class_name": "Warrior",
                        }
                    },
                }
            ),
            encoding="utf-8",
        )
        existing_db_path = str(Path(self.tmp.name) / "existing_char.db")
        pre_db = BotDatabase(existing_db_path)
        pre_db.update_character_vitals(char_name="Vesper", race="Elf", class_name="Psionicist", level=15)
        pre_db.close()

        cfg_existing = BotConfig(
            db_path=existing_db_path,
            profiles_path=str(profiles_path),
            non_combat_min_delay=0.0,
            non_combat_max_delay=0.0,
        )
        brain_existing = BotBrain(cfg_existing, clock=self.clock)
        try:
            st = brain_existing.db.get_character_state()
            self.assertEqual(st["char_name"], "Vesper")
            self.assertEqual(st["race"], "Elf")
            self.assertEqual(st["class_name"], "Psionicist")
        finally:
            brain_existing.db.close()

        # 2) Fresh DB with placeholder profile must NOT seed ExampleChar/Warrior
        fresh_db_path = str(Path(self.tmp.name) / "fresh_char.db")
        cfg_fresh = BotConfig(
            db_path=fresh_db_path,
            profiles_path=str(profiles_path),
            non_combat_min_delay=0.0,
            non_combat_max_delay=0.0,
        )
        brain = BotBrain(cfg_fresh, clock=self.clock)
        try:
            st0 = brain.db.get_character_state()
            self.assertIsNone(st0.get("char_name"))
            self.assertIsNone(st0.get("class_name"))

            # FAKE_MUD_FIXTURE: Mock MUD responses to startup inspection commands
            commands_before_first_plan: list[str] = []
            plan_called = False

            orig_plan = brain.planner.plan_next_task

            def spy_plan(state_arg: dict[str, Any]):
                nonlocal plan_called
                plan_called = True
                return orig_plan(state_arg)

            brain.planner.plan_next_task = spy_plan  # type: ignore[method-assign]

            async def fake_transport(cmd: str) -> list[str]:
                if not plan_called:
                    commands_before_first_plan.append(cmd)
                low = cmd.strip().lower()
                if low == "score":
                    lines = [
                        "Name : Nyx     Class : Psionicist   Race : Elf",
                        "Level : 18     Alignment : 0",
                        "Hitpoints : 140 of 160   Psi : 210 of 278   Move : 190 of 200",
                        "Practices : 8   Trains : 2",
                        "Experience : 45000   Total Copper : 3200   Glory : 12",
                    ]
                    brain.supplies.parse_score_stats(lines)
                    return lines
                if low == "equipment":
                    lines = [
                        "<wielded>            a glowing mindblade",
                        "<worn on head>       a silver circlet",
                    ]
                    return lines
                if low == "inventory":
                    return [
                        "You are carrying 2 of 20 items (14/120 lbs):",
                        "a healing potion",
                        "a leather backpack",
                    ]
                if low == "look":
                    return [
                        "Temple Square",
                        "A peaceful marble plaza.",
                        "Exits: north south east west",
                    ]
                if low == "where":
                    return [
                        "Area: Midgaard",
                        "Nyx                  Temple Square",
                    ]
                if low.startswith("help"):
                    return ["No help on that topic."]
                return []

            brain.gate = CommandGate(brain.db, fake_transport, is_stopped=lambda: brain.kill_switch_active, clock=self.clock)
            brain.prompt_manager.gate = brain.gate
            brain.crawler.gate = brain.gate
            brain.supplies.gate = brain.gate
            brain.equipment.gate = brain.gate
            brain.mapper.gate = brain.gate
            brain.combat.gate = brain.gate
            brain.skills.gate = brain.gate
            brain.orchestrator.gate = brain.gate

            # Pretend prompts are already verified and crawler already done so startup focuses cleanly
            brain.db.update_character_vitals(prompt_verified=1)
            brain.db.set_kv("crawl_completed", True)
            brain._http_session_active = True
            brain._http_heartbeat_seen = True
            brain._http_last_seen = brain._clock()
            brain.kill_switch_active = False

            async def run_startup_and_wait() -> None:
                brain.start_autonomous_if_ready()
                # Let startup sequence complete inspection before cancelling background loop
                for _ in range(30):
                    await asyncio.sleep(0.01)
                    if brain.db.get_character_state().get("room_key"):
                        break
                brain.engage_botstop("test_complete")
                await asyncio.sleep(0.01)

            asyncio.run(run_startup_and_wait())

            self.assertIn("score", commands_before_first_plan)
            self.assertIn("equipment", commands_before_first_plan)
            self.assertIn("inventory", commands_before_first_plan)
            self.assertIn("look", commands_before_first_plan)

            st_final = brain.db.get_character_state()
            self.assertEqual(st_final["char_name"], "Nyx")
            self.assertEqual(st_final["class_name"], "Psionicist")
            self.assertEqual(st_final["level"], 18)
            self.assertEqual(st_final["hp_max"], 160)
            self.assertEqual(st_final["resource_type"], "psi")
            self.assertEqual(st_final["resource_max"], 278)
            self.assertEqual(st_final["inventory_count"], 2)
            self.assertTrue(bool(st_final.get("room_key")))
            gear = {g["slot"]: g["item_name"] for g in brain.db.get_equipped_gear()}
            self.assertEqual(gear.get("wield"), "a glowing mindblade")
            self.assertEqual(gear.get("head"), "a silver circlet")
        finally:
            brain.db.close()

    def test_manual_score_output_updates_all_fields_via_on_incoming_line(self) -> None:
        cfg = BotConfig(
            db_path=str(Path(self.tmp.name) / "manual_score.db"),
            profiles_path=str(Path(self.tmp.name) / "missing_profiles.json"),
        )
        brain = BotBrain(cfg, clock=self.clock)
        try:
            # FAKE_MUD_FIXTURE: User types `score` directly in Mudlet (no _pending_capture)
            for ln in (
                "Name : Thorne   Class : Mage   Race : High-Elf",
                "Level : 22   Alignment : Good (450)",
                "Practices : 14   Trains : 4",
                "Hitpoints : 210 of 225   Mana : 310 of 350   Move : 180 of 180",
                "Experience : 98,500",
                "Total Copper : 12,400   Glory : 33",
            ):
                brain.on_incoming_line(ln, ln)

            st = brain.db.get_character_state()
            self.assertEqual(st["char_name"], "Thorne")
            self.assertEqual(st["class_name"], "Mage")
            self.assertEqual(st["race"], "High-Elf")
            self.assertEqual(st["level"], 22)
            self.assertEqual(st["alignment"], 450)
            self.assertEqual(st["practice_points"], 14)
            self.assertEqual(st["train_points"], 4)
            self.assertEqual(st["hp_cur"], 210)
            self.assertEqual(st["hp_max"], 225)
            self.assertEqual(st["resource_type"], "mana")
            self.assertEqual(st["resource_cur"], 310)
            self.assertEqual(st["resource_max"], 350)
            self.assertEqual(st["xp_cur"], 98500)
            self.assertEqual(st["total_copper"], 12400)
            self.assertEqual(st["glory"], 33)
        finally:
            brain.db.close()

    def test_bot_prompt_and_fprompt_update_resource_cur_max_type_for_mage_psi_and_bp(self) -> None:
        sp = StreamParser()

        # 1. Mage standard BOT prompt
        mage_evt = sp.try_parse_prompt(
            "[BOT|90/90hp 42/120m 0/0bp 100/100mv 250 1200/2000 Day Room:<#1716> ] >",
            "[BOT|90/90hp 42/120m 0/0bp 100/100mv 250 1200/2000 Day Room:<#1716> ] >",
        )
        self.assertIsNotNone(mage_evt)
        self.assertEqual(mage_evt.data["resource_type"], "mana")
        self.assertEqual(mage_evt.data["resource_cur"], 42)
        self.assertEqual(mage_evt.data["resource_max"], 120)

        # 2. Psionicist combat BOTF prompt
        psi_evt = sp.try_parse_prompt(
            "<BOTF|24/26hp 180/278psi 0/0bp 110/110mv 0 500/1500 Dusk Opp:bleeding Room:<#1716>>",
            "<BOTF|24/26hp 180/278psi 0/0bp 110/110mv 0 500/1500 Dusk Opp:bleeding Room:<#1716>>",
        )
        self.assertIsNotNone(psi_evt)
        self.assertEqual(psi_evt.data["resource_type"], "psi")
        self.assertEqual(psi_evt.data["resource_cur"], 180)
        self.assertEqual(psi_evt.data["resource_max"], 278)

        # 3. Vampire standard BOT prompt (including 0/110bp critical edge)
        vamp_evt = sp.try_parse_prompt(
            "[BOT|90/90hp 0/0m 0/110bp 100/100mv -700 1200/2000 Night Room:<#1716> ] >",
            "[BOT|90/90hp 0/0m 0/110bp 100/100mv -700 1200/2000 Night Room:<#1716> ] >",
        )
        self.assertIsNotNone(vamp_evt)
        self.assertEqual(vamp_evt.data["resource_type"], "bp")
        self.assertEqual(vamp_evt.data["resource_cur"], 0)
        self.assertEqual(vamp_evt.data["resource_max"], 110)

        # Verify BotBrain updates character_state on consecutive [BOT|...] prompts instead of freezing
        cfg = BotConfig(
            db_path=str(Path(self.tmp.name) / "prompt_res.db"),
            profiles_path=str(Path(self.tmp.name) / "missing_profiles.json"),
        )
        brain = BotBrain(cfg, clock=self.clock)
        try:
            brain.db.update_character_vitals(class_name="Psionicist", resource_type="psi", resource_cur=278, resource_max=278)
            brain.on_incoming_line(
                "[BOT|26/26hp 195/278psi 0/0bp 110/110mv 0 500/1500 Dusk Room:<#1716> ] >",
                "[BOT|26/26hp 195/278psi 0/0bp 110/110mv 0 500/1500 Dusk Room:<#1716> ] >",
                is_prompt_hint=True,
            )
            st1 = brain.db.get_character_state()
            self.assertEqual(st1["resource_type"], "psi")
            self.assertEqual(st1["resource_cur"], 195)
            self.assertEqual(st1["resource_max"], 278)

            brain.on_incoming_line(
                "<BOTF|20/26hp 155/278psi 0/0bp 110/110mv 0 500/1500 Dusk Opp:hurt Room:<#1716>>",
                "<BOTF|20/26hp 155/278psi 0/0bp 110/110mv 0 500/1500 Dusk Opp:hurt Room:<#1716>>",
                is_prompt_hint=True,
            )
            st2 = brain.db.get_character_state()
            self.assertEqual(st2["resource_cur"], 155)
        finally:
            brain.db.close()

    def test_live_prompt_forwarding_updates_combat_engine_rounds_burst_bp_and_prompt_death(self) -> None:
        cfg = BotConfig(
            db_path=str(Path(self.tmp.name) / "live_combat_prompts.db"),
            profiles_path=str(Path(self.tmp.name) / "missing_profiles.json"),
        )
        brain = BotBrain(cfg, clock=self.clock)
        try:
            rk = brain.db.upsert_room(1716, "Dark Alley", "Midgaard")
            brain.db.update_character_vitals(
                char_name="Dracul",
                class_name="Vampire",
                level=15,
                hp_cur=100,
                hp_max=100,
                resource_type="bp",
                resource_cur=80,
                resource_max=110,
                room_vnum=1716,
                room_key=rk,
                room_area="Midgaard",
            )
            brain.on_incoming_line("Your slash hits a city guard.", "Your slash hits a city guard.")
            self.assertIsNotNone(brain.combat.active_fight)

            # Round 1 prompt: took 35 damage, gained 10 bp
            p1 = "<BOTF|65/100hp 0/0m 90/110bp 100/100mv -700 1200/2000 Night Opp:scratches Room:<#1716>>"
            brain.on_incoming_line(p1, p1, is_prompt_hint=True)

            self.assertIsNotNone(brain.combat.active_fight)
            self.assertEqual(brain.combat.active_fight.rounds, 1)
            self.assertEqual(brain.combat.active_fight.round_damages, [35])
            self.assertEqual(brain.combat.active_fight.max_burst, 35)
            self.assertEqual(brain.combat.active_fight.resource_gained, 10)

            # Round 2 prompt: took 15 damage, spent 12 bp
            p2 = "<BOTF|50/100hp 0/0m 78/110bp 100/100mv -700 1200/2000 Night Opp:bleeding Room:<#1716>>"
            brain.on_incoming_line(p2, p2, is_prompt_hint=True)
            self.assertEqual(brain.combat.active_fight.rounds, 2)
            self.assertEqual(brain.combat.active_fight.round_damages, [35, 15])
            self.assertEqual(brain.combat.active_fight.max_burst, 35)
            self.assertEqual(brain.combat.active_fight.resource_used, 12)

            # Fatal prompt: hp drops to 0 -> prompt death ends active_fight & starts 15-min corpse timer
            p3 = "<BOTF|0/100hp 0/0m 78/110bp 100/100mv -700 1200/2000 Night Opp:bleeding Room:<#1716>>"
            brain.on_incoming_line(p3, p3, is_prompt_hint=True)
            self.assertIsNone(brain.combat.active_fight)
            rem = brain.survival.corpse_time_remaining()
            self.assertIsNotNone(rem)
            self.assertAlmostEqual(rem, 900.0, places=1)
        finally:
            brain.db.close()

    def test_cleric_prompt_with_nonzero_bp_max_stays_mana_and_heals_stale_bp_state(self) -> None:
        loriska_prompt = (
            "[BOT|64/64hp 146/146m 0/15bp 240/240mv evil 48724/45026 dusk Room:<#1716>  Style:E Flags:] >"
        )
        sp = StreamParser()
        evt = sp.try_parse_prompt(loriska_prompt, loriska_prompt)
        self.assertIsNotNone(evt)
        self.assertEqual(evt.data["resource_type"], "mana")
        self.assertEqual(evt.data["resource_cur"], 146)
        self.assertEqual(evt.data["resource_max"], 146)
        self.assertEqual(evt.data["bp_cur"], 0)
        self.assertEqual(evt.data["bp_max"], 15)

        cfg = BotConfig(
            db_path=str(Path(self.tmp.name) / "loriska_stage1.db"),
            profiles_path=str(Path(self.tmp.name) / "missing_profiles.json"),
        )
        brain = BotBrain(cfg, clock=self.clock)
        try:
            # Simulate stale Stage 1 DB row before fix + Cleric score/practice
            brain.db.upsert_skill("Cleric", "Spell", 1, "cure light", 0)
            brain.db.upsert_skill("Cleric", "Spell", 1, "armor", 0)
            brain.db.update_character_vitals(
                char_name="Loriska",
                class_name="Cleric",
                race="Drow",
                level=5,
                hp_cur=64,
                hp_max=64,
                resource_type="bp",
                resource_cur=0,
                resource_max=15,
                practice_points=1,
            )
            brain.skills.parse_practice_output(
                [
                    "[SPELLS]",
                    "armor                 0% bless                19% blindness             0%",
                    "cure light           21% cure serious         19% cause light          24%",
                    "You have 1 practice sessions left.",
                ],
                authoritative=True,
            )
            self.assertFalse(brain.survival.uses_blood_points())
            self.assertFalse(brain.blood.uses_blood())
            self.assertFalse(brain.blood.is_low_bp())
            self.assertFalse(brain.area_readiness._uses_blood_points(brain.db.get_character_state()))

            # Receiving live Cleric prompt self-heals character_state back to mana 146/146
            brain.on_incoming_line(loriska_prompt, loriska_prompt, is_prompt_hint=True)
            st = brain.db.get_character_state()
            self.assertEqual(st["resource_type"], "mana")
            self.assertEqual(st["resource_cur"], 146)
            self.assertEqual(st["resource_max"], 146)

            lacks, _, needs_summary = brain.orchestrator._compute_needs(st)
            self.assertNotIn("low_bp", lacks)
            self.assertNotIn("low_bp", needs_summary)
            self.assertIn("pending_training", needs_summary)
            plan = brain.planner.plan_next_task(st)
            self.assertNotEqual(plan.task_type, "bp_refill")
            self.assertEqual(plan.task_type, "training")

            # Conversely, Vampire with +mana gear (20/20m 90/110bp) stays on bp
            brain.db.update_character_vitals(
                char_name="Dracul",
                class_name="Vampire",
                race="Vampire",
                resource_type="bp",
                resource_cur=90,
                resource_max=110,
            )
            vamp_mana_gear_prompt = (
                "[BOT|400/400hp 20/20m 90/110bp 200/200mv -700 1000/5000 Night Room:<#1716> ] >"
            )
            brain.on_incoming_line(vamp_mana_gear_prompt, vamp_mana_gear_prompt, is_prompt_hint=True)
            vst = brain.db.get_character_state()
            self.assertTrue(brain.survival.uses_blood_points())
            self.assertEqual(vst["resource_type"], "bp")
            self.assertEqual(vst["resource_cur"], 90)
            self.assertEqual(vst["resource_max"], 110)

            # Shared #1716 vnum rooms produce distinct CommandGate fingerprints via room_key
            rk1 = brain.db.upsert_room(1716, "Underground Hideout", "Hobgoblin Keep")
            rk2 = brain.db.upsert_room(1716, "The Reading Room", "Hobgoblin Keep")
            brain.db.update_character_vitals(room_vnum=1716, room_key=rk1, last_prompt=loriska_prompt)
            fp1 = brain.gate.current_fingerprint()
            brain.db.update_character_vitals(room_vnum=1716, room_key=rk2, last_prompt=loriska_prompt)
            fp2 = brain.gate.current_fingerprint()
            self.assertNotEqual(fp1, fp2)
        finally:
            brain.db.close()


if __name__ == "__main__":
    unittest.main()
