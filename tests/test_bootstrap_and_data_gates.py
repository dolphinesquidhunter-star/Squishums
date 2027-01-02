"""Tests for Starter Bootstrap, Data Gates, Identify Queue, Book of the Lands, and Bootstrap Report."""

from __future__ import annotations

import asyncio
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from dod_bot_pkg.bootstrap import BootstrapManager, parse_help_start_facts
from dod_bot_pkg.bosses import BossEngine
from dod_bot_pkg.catalogue import CatalogueManager
from dod_bot_pkg.combat import CombatEngine
from dod_bot_pkg.command_gate import CommandGate
from dod_bot_pkg.config import BotConfig
from dod_bot_pkg.db import BotDatabase
from dod_bot_pkg.equipment import EquipmentManager
from dod_bot_pkg.login import LoginManager
from dod_bot_pkg.mapper import WorldMapper
from dod_bot_pkg.orchestrator import BotOrchestrator
from dod_bot_pkg.planner import TaskPlanner
from dod_bot_pkg.skills import SkillsManager
from dod_bot_pkg.supplies import SuppliesManager
from dod_bot_pkg.survival import SurvivalPlanner


HELP_START_SAMPLE = """
Welcome to Dawn of Demise!
- Bow to the Avatar of Hilorex for a little help.
- Hilorex gives food for 1 copper when you say "I need food".
- The Magical Room southwest of Hilorex regenerates mana fast.
- Say "I need a weapon" to the cyclopean blacksmith in the Smithy.
- New characters begin with a quest to slay Yigos.
Recommended Mob Levels: Ankheg: 17, Adventurer's: 2
"""

CHEST_13_OUTPUT = [
    "a chest of armor contains:",
    "( 4) leather leggings",
    "( 4) a leather belt",
    "( 4) a necklace of protection",
    "( 4) a medallion of defense",
    "( 4) a pair of leather gloves",
    "( 4) a plain basinet",
    "( 4) a fine fur cloak",
    "( 4) a pair of soft leather boots",
    "( 4) an iron bracer",
    "( 4) a bracelet of defense",
    "( 4) The Visor of Hilorex",
    "( 4) an iron breastplate",
    "( 4) The eye of Hilorex",
]


class TestBootstrapAndDataGates(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = str(Path(self._tmp.name) / "bootstrap_test.db")
        self.report_path = str(Path(self._tmp.name) / "docs" / "bootstrap_report.txt")
        self.db = BotDatabase(self.db_path)
        self.clock_now = [100.0]

    def tearDown(self) -> None:
        self.db.close()
        self._tmp.cleanup()

    def _clock(self) -> float:
        return self.clock_now[0]

    def test_help_start_fact_extraction_and_hilorex_say_no_login_capture(self) -> None:
        facts = parse_help_start_facts(HELP_START_SAMPLE)
        self.assertEqual(facts["smithy_phrase"], "say I need a weapon")
        self.assertEqual(facts["avatar_action"], "bow")
        self.assertEqual(facts["food_phrase"], "say I need food")
        self.assertEqual(facts["mana_regen_room"], "Magical Room southwest of Hilorex")
        self.assertEqual(facts["starter_quest"], "slay Yigos")
        self.assertEqual(facts["mob_levels"].get("Ankheg"), 17)
        self.assertEqual(facts["mob_levels"].get("Adventurer's"), 2)

        sent: list[str] = []

        async def fake_transport(cmd: str) -> list[str]:
            sent.append(cmd)
            if cmd == "say no":
                return [
                    "Hilorex nods sagely.",
                    "Visit the Smithy northeast of here and ask Gurg for a weapon.",
                ]
            return []

        gate = CommandGate(self.db, fake_transport, clock=self._clock)
        login = LoginManager(self.db, gate, lambda: None, initially_logged_in=True)

        async def run() -> None:
            res = await login.process_line("Do you know how to play Dawn of Demise? (Say yes or no)")
            self.assertEqual(res.get("action"), "hilorex_say_no")

        asyncio.run(run())
        self.assertEqual(sent, ["say no"])
        guides = self.db.get_starter_guide("say_no")
        self.assertEqual(len(guides), 1)
        self.assertIn("Gurg for a weapon", guides[0]["raw_text"])
        self.assertTrue(bool(self.db.get_kv("hilorex_say_no_done")))

    def test_unmapped_room_with_starter_vnum_does_not_activate_bootstrap(self) -> None:
        # A starter-looking vnum alone is insufficient; the mapped corridor must
        # identify this as the actual starter area before bootstrap is activated.
        room_key = self.db.upsert_room(
            1729,
            "Training Room",
            "Hobgoblin Keep",
            description="Practice your arsenal here. Exits: east",
            visited=True,
        )
        self.db.update_character_vitals(
            char_name="Testi",
            class_name="Angel",
            level=2,
            hp_cur=38,
            hp_max=38,
            room_key=room_key,
            room_vnum=1729,
            room_title="Training Room",
            room_area="Hobgoblin Keep",
        )
        boot = BootstrapManager(
            self.db,
            gate=None,
            mapper=None,
            equipment=None,
            skills=None,
            survival=None,
            clock=self._clock,
        )

        self.assertFalse(boot.is_in_or_near_hilorex())
        self.assertFalse(boot.can_acquire_hilorex_gear())
        self.assertFalse(boot.should_run())

    def test_skipped_chest_after_failed_route_is_terminal_not_retried_forever(self) -> None:
        room_key = self.db.upsert_room(
            1729,
            "Training Room",
            "Hobgoblin Keep",
            description="Practice your arsenal here. Exits: east",
            visited=True,
        )
        self.db.update_character_vitals(
            char_name="Testi",
            class_name="Angel",
            level=2,
            hp_cur=38,
            hp_max=38,
            room_key=room_key,
            room_vnum=1729,
            room_title="Training Room",
            room_area="Hobgoblin Keep",
        )
        self.db.upsert_bootstrap_step("starter_guide", "done")
        self.db.upsert_bootstrap_step(
            "route_to_chest",
            "failed",
            reason="route_mismatch:no_verified_northeast_exit_from:Training Room",
        )
        self.db.upsert_bootstrap_step(
            "starter_chest",
            "skipped",
            reason="skipped:route_to_chest_failed",
        )
        boot = BootstrapManager(
            self.db,
            gate=None,
            mapper=None,
            equipment=None,
            skills=None,
            survival=None,
            clock=self._clock,
        )

        self.assertEqual(boot.next_pending_step(), "move_to_smithy")
        self.assertNotEqual(boot.next_pending_step(), "starter_chest")

    def _seed_hobgoblin_starter_cartobot_corridor(self) -> None:
        for vnum, name, exits in (
            (1729, "Training Room", "east->#1716"),
            (1716, "Underground Hideout", "northeast->#1731"),
            (1731, "A Plain Underground Room, before the Smithy", "northeast->#1732 southwest->#1716"),
        ):
            self.db.upsert_cartobot_room(
                vnum=vnum,
                name=name,
                area="Hobgoblin Keep",
                area_slug="hobgoblin_keep",
                flags="",
                raw_exits=exits,
                reconciled_status="cartobot_only",
            )
        self.db.upsert_cartobot_room(
            vnum=1732,
            name="Hilorex's Smithy",
            area="Hobgoblin Keep",
            area_slug="hobgoblin_keep",
            raw_exits="southwest->#1731",
            reconciled_status="cartobot_only",
        )
        self.db.upsert_cartobot_exit(from_vnum=1729, direction="east", to_vnum=1716, conflict_status="unverified", exit_provenance="cartobot_web")
        self.db.upsert_cartobot_exit(from_vnum=1716, direction="northeast", to_vnum=1731, conflict_status="unverified", exit_provenance="cartobot_web")
        self.db.upsert_cartobot_exit(from_vnum=1731, direction="northeast", to_vnum=1732, conflict_status="unverified", exit_provenance="cartobot_web")
        self.db.upsert_cartobot_exit(from_vnum=1731, direction="southwest", to_vnum=1716, conflict_status="unverified", exit_provenance="cartobot_web")
        self.db.upsert_cartobot_exit(from_vnum=1732, direction="southwest", to_vnum=1731, conflict_status="unverified", exit_provenance="cartobot_web")
        self.db.conn.commit()

    def test_bootstrap_recognizes_starter_corridor_by_mapped_path_not_vnum(self) -> None:
        self._seed_hobgoblin_starter_cartobot_corridor()
        room_key = self.db.upsert_room(
            1729,
            "Training Room",
            "Hobgoblin Keep",
            description="Practice your arsenal here.",
            visited=True,
        )
        self.db.update_character_vitals(
            char_name="Testi",
            class_name="Angel",
            level=2,
            hp_cur=38,
            hp_max=38,
            room_key=room_key,
            room_vnum=1729,
            room_title="Training Room",
            room_area="Hobgoblin Keep",
        )
        boot = BootstrapManager(
            self.db,
            gate=None,
            mapper=None,
            equipment=None,
            skills=None,
            survival=None,
            clock=self._clock,
        )

        self.assertTrue(boot.is_in_or_near_hilorex())
        self.assertTrue(boot.should_run())

    def test_route_to_chest_follows_mapped_path_only_when_each_exit_is_live(self) -> None:
        self._seed_hobgoblin_starter_cartobot_corridor()
        start_key = self.db.upsert_room(
            1729,
            "Training Room",
            "Hobgoblin Keep",
            description="Practice your arsenal here.",
            visited=True,
        )
        self.db.update_character_vitals(
            char_name="Testi",
            class_name="Angel",
            level=2,
            hp_cur=38,
            hp_max=38,
            room_key=start_key,
            room_vnum=1729,
            room_title="Training Room",
            room_area="Hobgoblin Keep",
        )
        sent: list[str] = []

        def move_to(vnum: int, title: str, description: str, exits: str) -> list[str]:
            room_key = self.db.upsert_room(
                vnum, title, "Hobgoblin Keep", description=description,
                exits_raw=exits, visited=True,
            )
            self.db.update_character_vitals(
                room_key=room_key, room_vnum=vnum, room_title=title,
                room_area="Hobgoblin Keep",
            )
            return [title, description, f"Exits: {exits}"]

        async def fake_transport(command: str) -> list[str]:
            sent.append(command)
            if command == "look":
                return ["Training Room", "Practice your arsenal here.", "Exits: east"]
            if command == "east":
                return move_to(1716, "Underground Hideout", "A quiet hideout.", "northeast southwest")
            if command == "northeast":
                return move_to(
                    1731,
                    "A Plain Underground Room, before the Smithy",
                    "A small iron chest sits here.",
                    "northeast southwest",
                )
            return ["Huh?"]

        gate = CommandGate(self.db, fake_transport, clock=self._clock)
        boot = BootstrapManager(
            self.db, gate, None, None, None, None, clock=self._clock,
            report_path=self.report_path,
        )
        result = asyncio.run(boot._step_route_to_chest())

        self.assertEqual(result["status"], "done")
        self.assertEqual(sent, ["look", "east", "northeast"])
        self.assertEqual(self.db.get_character_state()["room_vnum"], 1731)

    def test_route_to_chest_does_not_follow_cartobot_edge_absent_from_live_look(self) -> None:
        self._seed_hobgoblin_starter_cartobot_corridor()
        room_key = self.db.upsert_room(
            1729,
            "Training Room",
            "Hobgoblin Keep",
            description="Practice your arsenal here.",
            visited=True,
        )
        stale_destination = self.db.upsert_room(
            1716, "Underground Hideout", "Hobgoblin Keep",
            description="A quiet hideout.", visited=True,
        )
        # A previously verified database edge must not override the current LOOK.
        self.db.upsert_room_exit(
            from_room_key=room_key, direction="east",
            to_room_key=stale_destination, verified=True,
        )
        self.db.update_character_vitals(
            char_name="Testi",
            class_name="Angel",
            level=2,
            hp_cur=38,
            hp_max=38,
            room_key=room_key,
            room_vnum=1729,
            room_title="Training Room",
            room_area="Hobgoblin Keep",
        )
        sent: list[str] = []

        async def fake_transport(command: str) -> list[str]:
            sent.append(command)
            if command == "look":
                return ["Training Room", "Practice your arsenal here.", "Exits: north"]
            return ["Unexpected movement"]

        gate = CommandGate(self.db, fake_transport, clock=self._clock)
        boot = BootstrapManager(self.db, gate, None, None, None, None, clock=self._clock)
        result = asyncio.run(boot._step_route_to_chest())

        self.assertEqual(result["status"], "failed")
        self.assertIn("mapped_route_exit_not_live_verified", result["reason"])
        self.assertEqual(sent, ["look"])

    def test_route_to_chest_rejects_same_vnum_in_wrong_area(self) -> None:
        self._seed_hobgoblin_starter_cartobot_corridor()
        start_key = self.db.upsert_room(
            1729, "Training Room", "Hobgoblin Keep",
            description="Practice your arsenal here.", visited=True,
        )
        self.db.update_character_vitals(
            char_name="Testi", class_name="Angel", level=2,
            hp_cur=38, hp_max=38, room_key=start_key, room_vnum=1729,
            room_title="Training Room", room_area="Hobgoblin Keep",
        )
        sent: list[str] = []

        async def fake_transport(command: str) -> list[str]:
            sent.append(command)
            if command == "look":
                return ["Training Room", "Practice your arsenal here.", "Exits: east"]
            if command == "east":
                wrong_key = self.db.upsert_room(
                    1716, "Underground Hideout", "Unrelated Area",
                    description="A similarly named room.", visited=True,
                )
                self.db.update_character_vitals(
                    room_key=wrong_key, room_vnum=1716,
                    room_title="Underground Hideout", room_area="Unrelated Area",
                )
                return ["Underground Hideout", "A similarly named room.", "Exits: west"]
            return ["Huh?"]

        gate = CommandGate(self.db, fake_transport, clock=self._clock)
        boot = BootstrapManager(self.db, gate, None, None, None, None, clock=self._clock)
        result = asyncio.run(boot._step_route_to_chest())

        self.assertEqual(result["status"], "failed")
        self.assertIn("mapped_route_room_identity_unverified", result["reason"])
        self.assertEqual(self.db.get_character_state()["room_area"], "Unrelated Area")
        self.assertEqual(sent, ["look", "east"])

    def test_bootstrap_live_look_does_not_reuse_persisted_exits_when_current_look_is_blind(self) -> None:
        room_key = self.db.upsert_room(
            1729, "Training Room", "Hobgoblin Keep",
            description="Practice your arsenal here.", visited=True,
        )
        destination = self.db.upsert_room(
            1716, "Underground Hideout", "Hobgoblin Keep",
            description="A quiet hideout.", visited=True,
        )
        self.db.upsert_room_exit(
            from_room_key=room_key, direction="east",
            to_room_key=destination, verified=True,
        )
        self.db.update_character_vitals(
            char_name="Testi", class_name="Angel", level=2,
            hp_cur=38, hp_max=38, room_key=room_key, room_vnum=1729,
            room_title="Training Room", room_area="Hobgoblin Keep",
        )

        async def fake_transport(command: str) -> list[str]:
            if command == "look":
                return ["You can't see a thing!"]
            return ["Unexpected command"]

        gate = CommandGate(self.db, fake_transport, clock=self._clock)
        mapper = WorldMapper(self.db, gate, clock=self._clock)
        boot = BootstrapManager(self.db, gate, mapper, None, None, None, clock=self._clock)
        lines = asyncio.run(boot._look_room_lines())

        self.assertEqual(lines, ["You can't see a thing!"])
        self.assertEqual(boot._live_exits_from_lines(lines), set())

    def test_look_area_hint_uses_cartobot_area_instead_of_hardcoded_hilorex(self) -> None:
        self.db.upsert_cartobot_room(
            vnum=1729,
            name="Training Room",
            area="Hobgoblin Keep",
            area_slug="hobgoblin_keep",
        )
        self.db.update_character_vitals(
            char_name="Testi",
            class_name="Angel",
            level=2,
            room_vnum=1729,
            room_title="Training Room",
            room_area="Unknown Area",
        )
        seen_areas: list[str] = []

        class FakeMapper:
            async def sync_current_room(self, current_area: str = "Unknown Area"):
                seen_areas.append(current_area)
                return None

        async def transport(command: str) -> list[str]:
            return ["Training Room", "Exits: east"] if command == "look" else []

        gate = CommandGate(self.db, transport, clock=self._clock)
        boot = BootstrapManager(
            self.db, gate, FakeMapper(), None, None, None, clock=self._clock
        )
        lines = asyncio.run(boot._look_room_lines())

        self.assertIn("Training Room", lines)
        self.assertEqual(seen_areas, ["Hobgoblin Keep"])

    def test_bootstrap_runs_for_partially_equipped_novice_missing_weapon(self) -> None:
        room_key = self.db.upsert_room(
            1729,
            "Magical Room",
            "Academy of Hilorex",
            description="Mana regenerates quickly here.",
            visited=True,
        )
        self.db.update_character_vitals(
            char_name="Novice",
            class_name="Warrior",
            level=1,
            hp_cur=25,
            hp_max=25,
            room_key=room_key,
            room_vnum=1729,
            room_title="Magical Room",
            room_area="Academy of Hilorex",
        )
        item_key = self.db.upsert_item(
            "a plain starter shirt",
            "shirt",
            item_type="armor",
            wear_location="body",
        )
        self.db.upsert_equipped_gear(
            slot="body",
            item_key=item_key,
            item_name="a plain starter shirt",
            keyword="shirt",
            score=1.0,
        )
        boot = BootstrapManager(
            self.db,
            gate=None,
            mapper=None,
            equipment=None,
            skills=None,
            survival=None,
            clock=self._clock,
        )

        self.assertEqual(len(self.db.get_equipped_gear()), 1)
        self.assertFalse(boot._has_baseline_gear())
        self.assertFalse(bool(self.db.get_kv("bootstrap_started")))
        self.assertFalse(bool(self.db.get_kv("hilorex_say_no_done")))
        self.assertTrue(
            boot.should_run(),
            "A novice with partial starter gear but no weapon must still run the chest/Smithy bootstrap.",
        )

    def test_bootstrap_done_marker_is_reopened_when_weapon_prerequisite_is_missing(self) -> None:
        room_key = self.db.upsert_room(
            1729,
            "Magical Room",
            "Academy of Hilorex",
            description="Mana regenerates quickly here.",
            visited=True,
        )
        self.db.update_character_vitals(
            char_name="Novice",
            class_name="Warrior",
            level=1,
            hp_cur=25,
            hp_max=25,
            room_key=room_key,
            room_vnum=1729,
            room_title="Magical Room",
            room_area="Academy of Hilorex",
        )
        for step in BootstrapManager.ORDERED_STEPS:
            self.db.upsert_bootstrap_step(step, "done")
        self.db.set_kv("bootstrap_started", True)
        self.db.set_kv("bootstrap_done", True)
        boot = BootstrapManager(
            self.db,
            gate=None,
            mapper=None,
            equipment=None,
            skills=None,
            survival=None,
            clock=self._clock,
        )

        self.assertTrue(
            boot.should_run(),
            "A stale completion marker must not suppress a missing wielded-weapon prerequisite.",
        )
        self.assertFalse(bool(self.db.get_kv("bootstrap_done")))
        self.assertIsNone(self.db.get_bootstrap_step("finalize"))
        self.assertEqual(boot.next_pending_step(), "finalize")

    def test_route_verification_fails_step_on_room_mismatch_and_suppresses_stuck(self) -> None:
        self._seed_hobgoblin_starter_cartobot_corridor()
        r_start = self.db.upsert_room(
            1729, "Training Room", "Hobgoblin Keep",
            description="Practice your arsenal here.", visited=True,
        )
        r_wrong = self.db.upsert_room(
            9999, "Dusty Closet", "Nowhere",
            description="Empty broom closet.", visited=True,
        )
        self.db.update_character_vitals(
            char_name="Novice",
            class_name="Mage",
            level=1,
            hp_cur=20,
            hp_max=20,
            resource_type="mana",
            resource_cur=100,
            resource_max=100,
            mv_cur=100,
            mv_max=100,
            room_key=r_start,
            room_vnum=1729,
            room_title="Training Room",
            room_area="Hobgoblin Keep",
        )
        self.db.set_kv("hilorex_say_no_done", True)

        async def fake_transport(cmd: str) -> list[str]:
            if cmd == "help start":
                return HELP_START_SAMPLE.strip().splitlines()
            if cmd == "look":
                return ["Training Room", "Practice your arsenal here.", "Exits: east"]
            if cmd == "east":
                self.db.update_character_vitals(
                    room_key=r_wrong, room_vnum=9999,
                    room_title="Dusty Closet", room_area="Nowhere",
                )
                return ["Dusty Closet", "Empty broom closet.", "Exits: southwest."]
            return []

        gate = CommandGate(self.db, fake_transport, clock=self._clock)
        surv = SurvivalPlanner(self.db, gate, clock=self._clock)
        skills = SkillsManager(self.db, gate, surv)
        cat = CatalogueManager(self.db, gate, surv, clock=self._clock)
        eq = EquipmentManager(self.db, gate, surv, catalogue=cat, clock=self._clock)
        mapper = WorldMapper(self.db, gate, clock=self._clock)
        boot = BootstrapManager(
            self.db, gate, mapper, eq, skills, surv,
            clock=self._clock, report_path=self.report_path,
        )
        combat = CombatEngine(self.db, gate, surv, cat, clock=self._clock)
        planner = TaskPlanner(self.db, surv, combat, skills, eq)
        orch = BotOrchestrator(
            db=self.db,
            gate=gate,
            survival=surv,
            combat=combat,
            skills=skills,
            equipment=eq,
            mapper=mapper,
            catalogue=cat,
            planner=planner,
            bootstrap=boot,
            clock=self._clock,
            stuck_timeout_sec=10.0,
        )
        orch.start("#botstart")
        # Simulate 5+ minutes elapsed before bootstrap step runs; active bootstrap step suppresses stuck detection
        self.clock_now[0] += 600.0
        orch.set_bootstrap_step_active(True, "route_to_chest")
        self.assertFalse(orch._update_progress_tracking(self.db.get_character_state()))
        orch.set_bootstrap_step_active(False)

        async def run() -> None:
            r1 = await orch.step_once()  # starter_guide
            self.assertEqual(r1["outcome"]["step"], "starter_guide")
            r2 = await orch.step_once()  # route_to_chest -> detects mapped destination mismatch
            self.assertEqual(r2["outcome"]["step"], "route_to_chest")
            self.assertEqual(r2["outcome"]["status"], "failed")
            self.assertIn("mapped_route_room_mismatch", r2["outcome"]["reason"])

        asyncio.run(run())
        step_row = self.db.get_bootstrap_step("route_to_chest")
        self.assertIsNotNone(step_row)
        self.assertEqual(step_row["status"], "failed")

    def _build_smithy_bootstrap(self, transport, look_lines=None):
        room_key = self.db.upsert_room(
            1732, "Hilorex's Smithy", "Academy of Hilorex",
            description="A huge Cyclopean blacksmith is here.", visited=True,
        )
        self.db.update_character_vitals(
            char_name="Novice", class_name="Warrior", level=1,
            hp_cur=25, hp_max=25, room_key=room_key, room_vnum=1732,
            room_title="Hilorex's Smithy", room_area="Academy of Hilorex",
        )

        async def wrapped_transport(cmd: str) -> list[str]:
            if cmd == "look":
                return look_lines or [
                    "Hilorex's Smithy",
                    "A huge Cyclopean blacksmith is here.",
                    "Exits: southwest",
                ]
            return await transport(cmd)

        gate = CommandGate(self.db, wrapped_transport, clock=self._clock)
        surv = SurvivalPlanner(self.db, gate, clock=self._clock)
        skills = SkillsManager(self.db, gate, surv)
        cat = CatalogueManager(self.db, gate, surv, clock=self._clock)
        eq = EquipmentManager(self.db, gate, surv, catalogue=cat, clock=self._clock)
        mapper = WorldMapper(self.db, gate, clock=self._clock)
        return BootstrapManager(
            self.db, gate, mapper, eq, skills, surv,
            clock=self._clock, report_path=self.report_path,
        )

    def test_starter_smithy_refuses_request_when_live_look_shows_chest_room(self) -> None:
        sent = []

        async def transport(cmd: str) -> list[str]:
            sent.append(cmd)
            if cmd == "inventory":
                return ["You are carrying nothing."]
            if cmd == "say I need a weapon":
                return ["Gurg hands you a steel sword."]
            return []

        boot = self._build_smithy_bootstrap(
            transport,
            look_lines=[
                "Plain Underground Room, before the Smithy",
                "A small iron chest sits here.",
                "Exits: northeast southwest",
            ],
        )
        result = asyncio.run(boot._step_starter_smithy())
        self.assertEqual(result["status"], "failed")
        self.assertIn("not_in_smithy", result["reason"])
        self.assertNotIn("inventory", sent)
        self.assertNotIn("say I need a weapon", sent)

    def test_starter_smithy_refuses_weapon_request_without_inventory_baseline(self) -> None:
        sent = []

        async def transport(cmd: str) -> list[str]:
            sent.append(cmd)
            if cmd == "inventory":
                return ["Ok."]
            return ["Gurg hands you a steel sword."]

        boot = self._build_smithy_bootstrap(transport)
        result = asyncio.run(boot._step_starter_smithy())
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["reason"], "inventory_baseline_unavailable_before_weapon_request")
        self.assertNotIn("say I need a weapon", sent)

    def test_starter_smithy_does_not_repeat_when_post_request_inventory_is_unreadable(self) -> None:
        inventory_reads = [0]
        asks = [0]

        async def transport(cmd: str) -> list[str]:
            if cmd == "inventory":
                inventory_reads[0] += 1
                return ["You are carrying nothing."] if inventory_reads[0] == 1 else ["Ok."]
            if cmd == "say I need a weapon":
                asks[0] += 1
                return ["Gurg hands you a steel sword."]
            return []

        boot = self._build_smithy_bootstrap(transport)
        result = asyncio.run(boot._step_starter_smithy())
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["reason"], "inventory_reconciliation_unavailable_after_weapon_request")
        self.assertEqual(asks[0], 1)

    def test_starter_smithy_does_not_repeat_after_unexpected_inventory_transfer(self) -> None:
        inventory_reads = [0]
        asks = [0]

        async def transport(cmd: str) -> list[str]:
            if cmd == "inventory":
                inventory_reads[0] += 1
                if inventory_reads[0] == 1:
                    return ["You are carrying nothing."]
                return ["You are carrying:", "a scroll of guidance"]
            if cmd == "say I need a weapon":
                asks[0] += 1
                return ["Gurg hands you a scroll of guidance."]
            return []

        boot = self._build_smithy_bootstrap(transport)
        result = asyncio.run(boot._step_starter_smithy())
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["reason"], "unexpected_inventory_change_after_weapon_request")
        self.assertEqual(asks[0], 1)

    def test_route_to_chest_refuses_to_move_when_exit_data_is_missing(self) -> None:
        room_key = self.db.upsert_room(
            1729, "Magical Room", "Academy of Hilorex",
            description="Mana regenerates quickly here.", visited=True,
        )
        avatar_key = self.db.upsert_room(
            1730, "Avatar of Hilorex's Chamber", "Academy of Hilorex",
            description="The Avatar stands before you.", visited=True,
        )
        self.db.upsert_room_exit(
            from_room_key=room_key, direction="northeast",
            to_room_key=avatar_key, verified=False,
        )
        self.db.update_character_vitals(
            char_name="Novice", class_name="Mage", level=1,
            hp_cur=25, hp_max=25, room_key=room_key, room_vnum=1729,
            room_title="Magical Room", room_area="Academy of Hilorex",
        )
        sent = []

        async def transport(cmd: str) -> list[str]:
            sent.append(cmd)
            if cmd == "look":
                return ["Magical Room", "Mana regenerates quickly here."]
            return ["Ok."]

        gate = CommandGate(self.db, transport, clock=self._clock)
        boot = BootstrapManager(self.db, gate, None, None, None, None, clock=self._clock)
        result = asyncio.run(boot._step_route_to_chest())
        self.assertEqual(result["status"], "failed")
        self.assertFalse(any(cmd in ("northeast", "southwest") for cmd in sent))

    def test_move_to_smithy_refuses_stale_verified_exit_absent_from_live_look(self) -> None:
        room_key = self.db.upsert_room(
            1731, "Plain Underground Room, before the Smithy", "Academy of Hilorex",
            description="A small iron chest sits here.", visited=True,
        )
        smithy_key = self.db.upsert_room(
            1732, "Hilorex's Smithy", "Academy of Hilorex",
            description="A huge Cyclopean blacksmith is here.", visited=True,
        )
        self.db.upsert_room_exit(
            from_room_key=room_key, direction="northeast",
            to_room_key=smithy_key, verified=True,
        )
        self.db.update_character_vitals(
            char_name="Novice", class_name="Warrior", level=1,
            hp_cur=25, hp_max=25, room_key=room_key, room_vnum=1731,
            room_title="Plain Underground Room, before the Smithy",
            room_area="Academy of Hilorex",
        )
        sent = []

        async def transport(cmd: str) -> list[str]:
            sent.append(cmd)
            if cmd == "look":
                return [
                    "Plain Underground Room, before the Smithy",
                    "A small iron chest sits here.",
                    "Exits: southwest",
                ]
            return ["Unexpected movement"]

        gate = CommandGate(self.db, transport, clock=self._clock)
        boot = BootstrapManager(self.db, gate, None, None, None, None, clock=self._clock)
        result = asyncio.run(boot._step_move_to_smithy())
        self.assertEqual(result["status"], "failed")
        self.assertIn("smithy_route_mismatch:no_live_northeast_exit", result["reason"])
        self.assertEqual(sent, ["look"])

    def test_full_bootstrap_chest_smithy_inventory_delta_recall_resume_and_report(self) -> None:
        # Test 3 distinct Gurg prose replies across 3 fresh characters (Cleric mace, Demon dagger, Warrior sword)
        scenarios = [
            (
                "Acolyte",
                "Cleric",
                "an iron mace",
                ["Gurg hands you a heavy iron mace blessed for temple service."],
                "mace",
                "bludgeon",
            ),
            (
                "Xar",
                "Demon",
                "a wicked jagged dagger",
                ["Gurg tosses a wicked jagged dagger at your feet and grunts."],
                "dagger",
                "pierce",
            ),
            (
                "Garrick",
                "Warrior",
                "a broad steel longsword",
                ["The cyclopean smith thrusts a broad steel longsword into your grip."],
                "sword",
                "slash",
            ),
        ]

        for idx, (char_name, class_name, gained_weapon, gurg_reply, exp_wtype, exp_wskill) in enumerate(scenarios):
            sub_tmp = Path(self._tmp.name) / f"char_{idx}"
            sub_tmp.mkdir(parents=True, exist_ok=True)
            db = BotDatabase(str(sub_tmp / "c.db"))
            rep = str(sub_tmp / "bootstrap_report.txt")
            try:
                r_magic = db.upsert_room(1729, "Magical Room", "Academy of Hilorex", description="Mana regenerates fast here.", visited=True)
                r_avatar = db.upsert_room(1730, "Avatar of Hilorex", "Academy of Hilorex", description="The Avatar of Hilorex watches.", visited=True)
                r_chest = db.upsert_room(
                    1731,
                    "Plain Underground Room, before the Smithy",
                    "Academy of Hilorex",
                    description="Smoke drifts from the smithy. A chest full of armor lies open.",
                    visited=True,
                )
                r_smithy = db.upsert_room(
                    1732,
                    "Hilorex's Smithy",
                    "Academy of Hilorex",
                    description="A huge Cyclopean blacksmith is here forging weapons and armor.",
                    visited=True,
                )
                db.upsert_room_exit(from_room_key=r_magic, direction="northeast", to_room_key=r_avatar, to_vnum=1730, verified=True)
                db.upsert_room_exit(from_room_key=r_avatar, direction="southwest", to_room_key=r_magic, to_vnum=1729, verified=True)
                db.upsert_room_exit(from_room_key=r_avatar, direction="northeast", to_room_key=r_chest, to_vnum=1731, verified=True)
                db.upsert_room_exit(from_room_key=r_chest, direction="southwest", to_room_key=r_avatar, to_vnum=1730, verified=True)
                db.upsert_room_exit(from_room_key=r_chest, direction="northeast", to_room_key=r_smithy, to_vnum=1732, verified=True)
                db.upsert_room_exit(from_room_key=r_smithy, direction="southwest", to_room_key=r_chest, to_vnum=1731, verified=True)

                db.update_character_vitals(
                    char_name=char_name,
                    class_name=class_name,
                    level=1,
                    hp_cur=25,
                    hp_max=25,
                    resource_type="mana",
                    resource_cur=100,
                    resource_max=100,
                    mv_cur=100,
                    mv_max=100,
                    room_key=r_magic,
                    room_vnum=1729,
                    room_title="Magical Room",
                    room_area="Academy of Hilorex",
                    practice_points=0,
                )
                db.set_kv("hilorex_say_no_done", True)

                inv_has_weapon = [False]
                inv_checks = [0]
                weapon_wielded = [False]
                smithy_asks = [0]
                clock_local = [500.0]

                async def fake_sleep(dur: float) -> None:
                    clock_local[0] += dur

                async def fake_transport(cmd: str) -> list[str]:
                    nonlocal gained_weapon, gurg_reply, exp_wskill
                    cur_vnum = db.get_character_state().get("room_vnum")
                    if cmd == "help start":
                        return HELP_START_SAMPLE.strip().splitlines()
                    if cmd == "help recall":
                        return ["Syntax: recall | recall set (1 -- Hilorex, 2 -- Blackmoor Square)"]
                    if cmd == "recall set":
                        return ["Choose recall point: 1 -- Hilorex, 2 -- Blackmoor Square"]
                    if cmd == "1":
                        return ["Recall point set to: 1 -- Hilorex."]
                    if cmd == f"help {exp_wskill}" or cmd == f"help {exp_wtype}":
                        return [f"Weapon skill {exp_wskill} covers {exp_wtype} weapons in combat."]
                    if cmd == "look":
                        if cur_vnum == 1729:
                            return ["Magical Room", "Mana regenerates fast here.", "Exits: northeast."]
                        if cur_vnum == 1730:
                            return ["Avatar of Hilorex", "The Avatar of Hilorex smiles gently.", "Exits: northeast southwest."]
                        if cur_vnum == 1731:
                            return [
                                "Plain Underground Room, before the Smithy",
                                "Smoke drifts from the smithy. A small iron chest sits open. A chest full of armor lies open.",
                                "Exits: northeast southwest.",
                            ]
                        if cur_vnum == 1732:
                            return [
                                "Hilorex's Smithy",
                                "A huge Cyclopean blacksmith is here forging weapons and armor.",
                                "Gurg looks up from his work momentarily as you enter.",
                                'Gurg tells you, "I make what can, so only take what need."',
                                "Exits: southwest.",
                            ]
                    if cmd == "bow":
                        return ["You bow deeply before the Avatar of Hilorex."]
                    if cmd == "northeast":
                        if cur_vnum == 1729:
                            db.update_character_vitals(room_key=r_avatar, room_vnum=1730, room_title="Avatar of Hilorex")
                            return ["Avatar of Hilorex", "The Avatar of Hilorex watches.", "Exits: northeast southwest."]
                        if cur_vnum == 1730:
                            db.update_character_vitals(room_key=r_chest, room_vnum=1731, room_title="Plain Underground Room, before the Smithy")
                            return [
                                "Plain Underground Room, before the Smithy",
                                "Smoke drifts from the smithy. A chest full of armor lies open.",
                                "Exits: northeast southwest.",
                            ]
                        if cur_vnum == 1731:
                            db.update_character_vitals(room_key=r_smithy, room_vnum=1732, room_title="Hilorex's Smithy")
                            return [
                                "Hilorex's Smithy",
                                "A huge Cyclopean blacksmith is here forging weapons and armor.",
                                "Gurg looks up from his work momentarily as Novice enters.",
                                'Gurg tells you, "I make what can, so only take what need."',
                                "Exits: southwest.",
                            ]
                    if cmd == "look in chest":
                        return list(CHEST_13_OUTPUT)
                    if cmd.startswith("get "):
                        kw = cmd.split()[1]
                        if kw == "hilorex":
                            return ["You do not see that here."]
                        if kw == "visor":
                            return ["You get The Visor of Hilorex from a chest of armor."]
                        return [f"You get {kw} from a chest of armor."]
                    if cmd == "wear visor":
                        return ["You cannot wear The Visor of Hilorex due to your class."]
                    if cmd.startswith("wear "):
                        return ["You wear it."]
                    if cmd == "equipment":
                        base = [
                            "You are using:",
                            "<worn on body>      an iron breastplate",
                            "<worn around neck>  a necklace of protection",
                            "<worn around neck>  a medallion of defense",
                        ]
                        if weapon_wielded[0]:
                            base.append(f"<wielded>           {gained_weapon}")
                        return base
                    if cmd == "say I need a weapon":
                        smithy_asks[0] += 1
                        # For Warrior (idx == 2), test 1 failed delivery -> retry after 30s -> succeeds!
                        if idx == 2 and smithy_asks[0] == 1:
                            return ["Gurg mutters and hammers the anvil, distracted."]
                        inv_has_weapon[0] = True
                        return list(gurg_reply)
                    if cmd == "inventory":
                        inv_checks[0] += 1
                        lines = ["You are carrying:"]
                        if inv_has_weapon[0]:
                            lines.append(f"  {gained_weapon}")
                        return lines
                    if idx == 2 and cmd == "wield longsword":
                        return ["You do not have that item."]
                    if cmd.startswith("wield "):
                        weapon_wielded[0] = True
                        return [f"You wield {gained_weapon}."]
                    if cmd.startswith("examine "):
                        return [f"You examine {gained_weapon}. It looks like a standard {exp_wtype}."]
                    return []

                gate = CommandGate(db, fake_transport, clock=lambda: clock_local[0])
                surv = SurvivalPlanner(db, gate, clock=lambda: clock_local[0])
                skills = SkillsManager(db, gate, surv)
                cat = CatalogueManager(db, gate, surv, clock=lambda: clock_local[0])
                eq = EquipmentManager(db, gate, surv, catalogue=cat, clock=lambda: clock_local[0])
                mapper = WorldMapper(db, gate, clock=lambda: clock_local[0])
                boot = BootstrapManager(
                    db,
                    gate,
                    mapper,
                    eq,
                    skills,
                    surv,
                    clock=lambda: clock_local[0],
                    sleep_fn=fake_sleep,
                    report_path=rep,
                )

                async def run_all() -> None:
                    while not bool(db.get_kv("bootstrap_done")):
                        await boot.run_next_step()

                asyncio.run(run_all())

                self.assertTrue(bool(db.get_kv("bootstrap_done")))
                # Resume check: calling should_run() must now be False
                self.assertFalse(boot.should_run())
                # Verify checkpointing skips already done steps cleanly
                self.assertIsNone(boot.next_pending_step())

                if idx < 2:
                    self.assertEqual(smithy_asks[0], 1)
                else:
                    self.assertEqual(smithy_asks[0], 2)
                    self.assertGreaterEqual(clock_local[0], 530.0)

                sw = db.get_starter_weapons(class_name)
                self.assertEqual(len(sw), 1)
                self.assertEqual(sw[0]["weapon_name"], gained_weapon)
                self.assertEqual(sw[0]["weapon_type"], exp_wtype)
                self.assertEqual(sw[0]["weapon_skill"], exp_wskill)
                if idx == 2:
                    wielded_rows = db.get_equipped_gear("wield")
                    self.assertEqual(wielded_rows[0]["keyword"], "steel")
                self.assertEqual(db.get_kv("recall_choice"), {"option": "1 -- Hilorex", "command": "recall set -> 1"})

                # Chest queued unidentified items since Lv1 char has no identify skill yet
                queued = db.get_pending_identify_queue()
                self.assertGreaterEqual(len(queued), 13)
                # Class restriction logged
                self.assertTrue(db.is_item_restricted_for_class("The Visor of Hilorex", class_name))

                report_txt = Path(rep).read_text(encoding="utf-8")
                self.assertIn("starter_guide: [done]", report_txt)
                self.assertIn("starter_chest: [done]", report_txt)
                self.assertIn("starter_smithy: [done]", report_txt)
                self.assertIn(gained_weapon, report_txt)
                self.assertIn("skipped: no item data", report_txt)
            finally:
                db.close()

    def test_data_gates_queue_drain_and_book_of_the_lands(self) -> None:
        # Mage Lv 1: identify unlocks at Lv 10; < 10 item_stats -> all gear/boss/charisma gates skip!
        self.db.upsert_skill("Mage", "spell", 10, "identify", 80)
        self.db.upsert_character_skill(
            char_name="Apprentice", class_name="Mage", skill_type="spell",
            skill_name="identify", unlocked_level=10, current_pct=80, adept_pct=80, category="utility",
        )
        r_town = self.db.upsert_room(100, "Town Square", "Knat", visited=True)
        r_shop = self.db.upsert_room(101, "Nestor's Curios", "Knat", visited=True)
        self.db.upsert_room_exit(from_room_key=r_town, direction="east", to_room_key=r_shop, to_vnum=101, verified=True)
        self.db.update_character_vitals(
            char_name="Apprentice",
            class_name="Mage",
            level=1,
            hp_cur=30,
            hp_max=30,
            resource_type="mana",
            resource_cur=100,
            resource_max=100,
            mv_cur=100,
            mv_max=100,
            gold=20,
            room_key=r_town,
            room_vnum=100,
            room_area="Knat",
            practice_points=0,
        )
        self.db.set_kv("bootstrap_done", True)

        # Populate a shop upgrade candidate (without item_stats reaching 10 rows)
        k_ring = self.db.upsert_item(
            name="a silver ring",
            keywords="ring",
            item_type="armor",
            wear_location="finger",
            stats=[("Armor class", "25")],  # 1 item_stats row (< 10)
        )
        sh_k = self.db.upsert_shop(shopkeeper="Armorer", room_key=r_town, room_vnum=100, area="Knat", raw_list_text="a silver ring 10 gold")
        self.db.upsert_shop_item(
            shop_key=sh_k,
            item_name="a silver ring",
            price=10,
            currency="gold",
            level=1,
            qty_text=None,
            raw_line="a silver ring 10 gold",
        )

        sent: list[str] = []

        async def fake_transport(cmd: str) -> list[str]:
            sent.append(cmd)
            if cmd.startswith("cast 'identify'"):
                kw = cmd.split()[-1]
                return [
                    f"Object '{kw}' is armor, special properties: none.",
                    "Its weight is 2, value is 50, and level is 1.",
                    "Armor class is 5.",
                    "Wear location: legs.",
                ]
            if cmd == "help book of the lands":
                return ["No help on 'book of the lands'."]
            if cmd == "help book":
                return ["Syntax: study <book> to identify items."]
            if cmd == "examine book":
                return ["A leather-bound Book of the lands used to identify items."]
            return []

        gate = CommandGate(self.db, fake_transport, clock=self._clock)
        surv = SurvivalPlanner(self.db, gate, clock=self._clock)
        skills = SkillsManager(self.db, gate, surv)
        cat = CatalogueManager(self.db, gate, surv, clock=self._clock)
        eq = EquipmentManager(self.db, gate, surv, catalogue=cat, clock=self._clock)
        sup = SuppliesManager(self.db, gate, equipment=eq)
        bosses = BossEngine(self.db, gate, surv, skills=skills, clock=self._clock)
        combat = CombatEngine(self.db, gate, surv, cat, clock=self._clock)
        planner = TaskPlanner(self.db, surv, combat, skills, eq, bosses=bosses, supplies=sup)

        self.assertFalse(cat.is_identify_capable())
        self.assertFalse(eq.has_sufficient_item_data())
        self.assertIsNone(eq.evaluate_gear_run())

        boss_rd = bosses.evaluate_boss_readiness_gated("Yigos", target_room_key=r_town)
        self.assertTrue(boss_rd["skipped"])
        self.assertEqual(boss_rd["reason"], "skipped: no item data")
        self.assertEqual(boss_rd["recommended_goal"], "levelling")

        cha_ok, cha_reason = sup.can_charisma_swap()
        self.assertFalse(cha_ok)
        self.assertEqual(cha_reason, "skipped: no item data")

        task = planner.plan_next_task(self.db.get_character_state())
        self.assertEqual(task.task_type, "travel")
        self.assertEqual(task.metadata.get("data_gate_reason"), "skipped: no item data")

        # Enqueue an item while identify_capable == False -> examine fallback queues it
        res_fb = asyncio.run(eq.identify_item("leggings", item_name_hint="leather leggings"))
        self.assertFalse(res_fb["identified"])
        self.assertGreaterEqual(len(self.db.get_pending_identify_queue()), 1)

        # Book of the lands: needs Nestor catalog + gold + path
        plan_missing = sup.plan_book_of_the_lands_purchase()
        self.assertFalse(plan_missing["ready"])

        nestor_shop = self.db.upsert_shop(shopkeeper="Nestor", room_key=r_shop, room_vnum=101, area="Knat", raw_list_text="Book of the lands 50 gold")
        self.db.upsert_shop_item(
            shop_key=nestor_shop,
            item_name="Book of the lands",
            price=50,
            currency="gold",
            level=1,
            qty_text=None,
            raw_line="Book of the lands 50 gold",
        )
        plan_poor = sup.plan_book_of_the_lands_purchase()
        self.assertFalse(plan_poor["ready"])
        self.assertIn("insufficient_funds", plan_poor["reason"])

        self.db.update_character_vitals(gold=100)
        plan_ok = sup.plan_book_of_the_lands_purchase()
        self.assertTrue(plan_ok["ready"])
        self.assertEqual(plan_ok["path"], [("east", r_shop)])

        # Verify book usage via real help/examine (never guesses command)
        ver = asyncio.run(sup.verify_book_of_the_lands_usage())
        self.assertTrue(ver["verified"])
        self.assertTrue(cat.is_identify_capable())

        # Drain queued items once identify_capable turns True
        self.db.set_kv("book_of_the_lands_verified", None)
        self.db.update_character_vitals(level=10)
        self.assertTrue(cat.is_identify_capable())
        drained = asyncio.run(eq.drain_identify_queue(max_items=5))
        self.assertGreaterEqual(drained["drained"], 1)
        self.assertEqual(self.db.get_pending_identify_queue(), [])
        _ = k_ring


if __name__ == "__main__":
    unittest.main()
