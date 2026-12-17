"""End-to-end verification tests for the Complete Autonomous Character Progression Loop.

Tests through real BotBrain + BotOrchestrator + TaskPlanner + BotIntegrationHub +
CommandGate (simulated Mudlet transport) without external network access:
1. Full assessment (`TaskPlanner.assess_character_progression`).
2. Skill unlock & trainer travel (including Cartobot #1729 fallback hint), practice
   execution, percentage verification, and integration event emissions.
3. Equipment progression enforcing level, alignment, single/multiclass, and
   attribute stat prerequisites (`Requires str >= 16`) + `equipment_changed` event.
4. Offline-first area selection & Hobgoblin Keep graduation without Cartobot network.
5. Dynamic mid-route blocked-exit rerouting inside `BotOrchestrator` without loops.
6. Level-up adaptive reassessment + `#botstop` halt + Loriska/Vaelorik session isolation.
"""

from __future__ import annotations

import asyncio
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from dod_bot_pkg.brain import BotBrain
from dod_bot_pkg.cartobot_importer import import_cartobot_web_snapshot
from dod_bot_pkg.command_gate import CommandGate
from dod_bot_pkg.config import (
    ActiveCharacterSession,
    BotConfig,
    CharacterCredentials,
    CharacterProfile,
)
from dod_bot_pkg.login import LoginState
from dod_bot_pkg.planner import PlannedTask


class TestAutonomousProgressionLoop(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "auton_prog.db"
        self.sent: list[str] = []
        self._transport_fn = self._default_transport
        self.brain = BotBrain(
            BotConfig(
                db_path=self.db_path,
                cartobot_sync_enabled=False,
                mud_host="127.0.0.1",
                mud_port=4000,
            ),
            simulation_isolated=True,
        )
        gate = CommandGate(
            self.brain.db,
            self._dispatch_transport,
            is_stopped=lambda: self.brain.kill_switch_active,
        )
        self.brain.bind_command_gate(gate)
        self.brain.kill_switch_active = False
        self.brain.orchestrator.kill_switch_active = False
        self.brain.login.state = LoginState.LOGGED_IN
        self.brain.db.update_character_vitals(
            char_name="Loriska",
            class_name="Warrior",
            race="Human",
            level=5,
            hp_cur=95,
            hp_max=100,
            resource_type="mana",
            resource_cur=50,
            resource_max=50,
            mv_cur=100,
            mv_max=100,
            alignment=400,
            gold=150,
            total_copper=15000,
            practice_points=4,
            train_points=1,
            strength=13,
            intelligence=12,
            wisdom=12,
            dexterity=14,
            constitution=14,
            charisma=11,
            luck=10,
        )

    def tearDown(self) -> None:
        self.brain.db.close()
        self.tmp.cleanup()

    async def _default_transport(self, cmd: str) -> list[str]:
        return ["Ok."]

    async def _dispatch_transport(self, cmd: str) -> list[str]:
        self.sent.append(cmd)
        return await self._transport_fn(cmd)

    def test_01_full_character_progression_assessment_and_stat_gear_restrictions(self) -> None:
        # Equip one weak weapon and record two inventory gear candidates (one blocked by stat_str < 16)
        bronze_key = self.brain.db.upsert_item(
            name="bronze dagger",
            keywords="bronze dagger",
            item_type="weapon",
            wear_location="wield",
            level=1,
            raw_identify_text="Object 'bronze dagger' is type weapon, extra flags none.",
            stats=[("damage", "2d4"), ("hitroll", "+1")],
        )
        self.brain.db.upsert_equipped_gear(
            slot="wield", item_key=bronze_key, item_name="bronze dagger", keyword="dagger", score=5.0
        )

        heavy_key = self.brain.db.upsert_item(
            name="heavy warhammer",
            keywords="heavy warhammer",
            item_type="weapon",
            wear_location="wield",
            level=4,
            special_properties="Requires str >= 16",
            raw_identify_text="Object 'heavy warhammer' is type weapon. Requires str >= 16.",
            stats=[("damage", "4d8"), ("damroll", "+5")],
        )
        sword_key = self.brain.db.upsert_item(
            name="steel longsword",
            keywords="steel longsword",
            item_type="weapon",
            wear_location="wield",
            level=5,
            special_properties="Requires str >= 12",
            raw_identify_text="Object 'steel longsword' is type weapon. Requires str >= 12.",
            stats=[("damage", "3d6"), ("hitroll", "+2"), ("damroll", "+3")],
        )

        # Heavy warhammer blocked by STR 13 < 16; Steel longsword allowed
        ok_heavy, why_heavy = self.brain.equipment.check_item_restrictions(
            self.brain.db.get_item_with_stats(heavy_key)
        )
        self.assertFalse(ok_heavy)
        self.assertIn("stat_restricted:str(13)<16", why_heavy or "")

        ok_sword, why_sword = self.brain.equipment.check_item_restrictions(
            self.brain.db.get_item_with_stats(sword_key)
        )
        self.assertTrue(ok_sword, msg=f"Unexpected restriction: {why_sword}")

        # Seed unlocked untrained skill & inspect complete progression snapshot
        self.brain.db.upsert_skill("Warrior", "skill", 5, "second attack", 85)
        self.brain.db.upsert_character_skill(
            char_name="Loriska",
            class_name="Warrior",
            skill_name="second attack",
            skill_type="skill",
            unlocked_level=5,
            current_pct=0,
            adept_pct=85,
            category="combat",
            practice_verified=False,
        )
        prog = self.brain.planner.assess_character_progression()
        self.assertEqual(prog["identity"]["level"], 5)
        self.assertEqual(prog["stats"]["str"], 13)
        self.assertTrue(prog["skills"]["needs_skill_training"])
        self.assertIn("second attack", prog["skills"]["untrained_skills"])
        self.assertIn("area_selection", prog)

    def test_02_skill_progression_cartobot_trainer_fallback_and_events(self) -> None:
        rk_start = self.brain.db.upsert_room(1700, "Market Square", "Town of Blackmoor", visited=True)
        self.brain.db.update_character_vitals(
            room_key=rk_start,
            room_vnum=1700,
            room_title="Market Square",
            room_area="Town of Blackmoor",
        )
        # Seed Cartobot-only training room #1729 north of #1700 (no local trainer room!)
        import_cartobot_web_snapshot(
            self.brain.db,
            {
                "rooms": [
                    {"vnum": 1700, "name": "Market Square", "area": "Town of Blackmoor"},
                    {"vnum": 1729, "name": "Training Room", "area": "Town of Blackmoor", "flags": "no-fight"},
                ],
                "exits": [{"from_vnum": 1700, "direction": "north", "to_vnum": 1729}],
            },
        )
        self.brain.db.upsert_skill("Warrior", "skill", 4, "parry", 85)
        self.brain.db.upsert_character_skill(
            char_name="Loriska",
            class_name="Warrior",
            skill_name="parry",
            skill_type="skill",
            unlocked_level=4,
            current_pct=0,
            adept_pct=85,
            category="combat",
            practice_verified=False,
        )
        self.brain.db.upsert_help_topic(
            primary_keyword="PRACTICE",
            min_level=0,
            aliases=["PRACTICE"],
            keywords_raw="PRACTICE",
            body_raw_ansi="Visit your guildmaster or skills master to practice.",
            body_plain="Visit your guildmaster or skills master to practice.",
        )
        self.brain.db.upsert_help_topic(
            primary_keyword="WARRIOR",
            min_level=0,
            aliases=["WARRIOR"],
            keywords_raw="WARRIOR",
            body_raw_ansi="Warrior Training Room.",
            body_plain="Warrior Training Room.",
        )
        self.brain.db.upsert_help_topic(
            primary_keyword="TRAIN",
            min_level=0,
            aliases=["TRAIN"],
            keywords_raw="TRAIN",
            body_raw_ansi="Syntax: train <str|int|wis|dex|con>",
            body_plain="Syntax: train <str|int|wis|dex|con>",
        )

        # Fake Mudlet transport handling movement to #1729 and stateful `practice parry`
        prac_state = {"pct": 0, "left": 4}

        async def transport(cmd: str) -> list[str]:
            cl = cmd.strip().lower()
            if cl == "north":
                rk_t = self.brain.db.upsert_room(1729, "Training Room", "Town of Blackmoor", visited=True)
                self.brain.db.update_character_vitals(
                    room_key=rk_t, room_vnum=1729, room_title="Training Room", room_area="Town of Blackmoor"
                )
                return [
                    "Training Room",
                    "The warrior trainer is standing here.",
                    "[Exits: south]",
                    "<95/100hp 50/50m 99/100mv>",
                ]
            if cl == "look":
                return [
                    "Training Room",
                    "The warrior trainer is standing here.",
                    "[Exits: south]",
                    "<95/100hp 50/50m 99/100mv>",
                ]
            if cl.startswith("practice parry"):
                prac_state["pct"] = min(85, prac_state["pct"] + 40)
                prac_state["left"] = max(0, prac_state["left"] - 1)
                return [
                    f"You practice parry ({prac_state['pct']}%).",
                    f"You have {prac_state['left']} practice sessions left.",
                ]
            if cl == "practice":
                return [
                    f"parry               {prac_state['pct']}%",
                    f"You have {prac_state['left']} practice sessions left.",
                ]
            if cl.startswith("train "):
                self.brain.db.update_character_vitals(train_points=0, strength=14)
                return ["Your strength increases!"]
            return ["Ok."]

        self._transport_fn = transport
        trainer = asyncio.run(self.brain.skills.find_class_trainer())
        self.assertIsNotNone(trainer)
        self.assertEqual(trainer.vnum, 1729)
        self.assertEqual(trainer.path[0][0], "north")

        res_train = asyncio.run(self.brain.skills.train_unlocked_skills(mapper=self.brain.mapper))
        self.assertTrue(any(t["skill"] == "parry" and t["pct"] >= 40 for t in res_train["trained"]))
        # Verify integration events were emitted
        unlocked_evts = self.brain.integration.get_recent_events("skill_unlocked", limit=10)
        prac_evts = self.brain.integration.get_recent_events("practice_synced", limit=10)
        self.assertTrue(len(unlocked_evts) >= 1)
        self.assertTrue(len(prac_evts) >= 1)

    def test_03_equip_upgrade_emits_equipment_changed_and_refreshes_loadout(self) -> None:
        sword_key = self.brain.db.upsert_item(
            name="steel longsword",
            keywords="steel longsword",
            item_type="weapon",
            wear_location="wield",
            level=5,
            raw_identify_text="Object 'steel longsword' is type weapon, extra flags none.",
            stats=[("damage", "3d6"), ("hitroll", "+2"), ("damroll", "+3")],
        )

        async def transport(cmd: str) -> list[str]:
            if cmd.strip().lower() == "score":
                return ["Hitroll: +5   Damroll: +5   Armor: 10"]
            return ["You wield a steel longsword."]

        self._transport_fn = transport
        res = asyncio.run(self.brain.equipment.equip_if_upgrade("longsword", sword_key))
        self.assertTrue(res["equipped"])
        evts = self.brain.integration.get_recent_events("equipment_changed", limit=10)
        self.assertTrue(any(e["payload"].get("item_name") == "steel longsword" for e in evts))

    def test_04_orchestrator_blocked_edge_recovery_reroutes_without_spin_loop(self) -> None:
        # Graph: start(A) -> blocked_north(B) -> goal(D), AND start(A) -> east(C) -> north(D)
        rk_a = self.brain.db.upsert_room(500, "Crossroads", "Shire", visited=True)
        rk_b = self.brain.db.upsert_room(501, "Caved Tunnel", "Shire", visited=True)
        rk_c = self.brain.db.upsert_room(502, "Garden Path", "Shire", visited=True)
        rk_d = self.brain.db.upsert_room(
            503, "Goblin Camp", "Shire", mobs_seen=["a goblin sentry"], visited=True
        )
        # Note: A -> north -> B fails live; A -> east -> C -> north -> D works!
        self.brain.db.upsert_room_exit(from_room_key=rk_a, direction="north", to_room_key=rk_b, to_vnum=501, verified=True)
        self.brain.db.upsert_room_exit(from_room_key=rk_b, direction="east", to_room_key=rk_d, to_vnum=503, verified=True)
        self.brain.db.upsert_room_exit(from_room_key=rk_a, direction="east", to_room_key=rk_c, to_vnum=502, verified=True)
        self.brain.db.upsert_room_exit(from_room_key=rk_c, direction="north", to_room_key=rk_d, to_vnum=503, verified=True)
        self.brain.db.update_character_vitals(room_key=rk_a, room_vnum=500, room_title="Crossroads", room_area="Shire")

        async def transport(cmd: str) -> list[str]:
            cl = cmd.strip().lower()
            cur = self.brain.db.get_character_state().get("room_key")
            if cur == rk_a and cl == "north":
                return ["Alas, a collapsed gate blocks your way north."]
            if cur == rk_a and cl == "east":
                self.brain.db.update_character_vitals(room_key=rk_c, room_vnum=502, room_title="Garden Path", room_area="Shire")
                return ["Garden Path", "A quiet path.", "[Exits: north west]", "<95/100hp 50/50m 99/100mv>"]
            if cur == rk_c and cl == "north":
                self.brain.db.update_character_vitals(room_key=rk_d, room_vnum=503, room_title="Goblin Camp", room_area="Shire")
                return ["Goblin Camp", "a goblin sentry is standing here.", "[Exits: south]", "<95/100hp 50/50m 98/100mv>"]
            if cl == "look":
                return ["Goblin Camp", "a goblin sentry is standing here.", "[Exits: south]", "<95/100hp 50/50m 98/100mv>"]
            return ["Ok."]

        self._transport_fn = transport
        self.brain.db.set_kv("bootstrap_done", True)
        self.brain.db.update_character_vitals(prompt_verified=1)
        plan = PlannedTask(
            task_type="travel",
            category="hunting",
            reason="Travel to goblin sentry",
            target=rk_d,
            metadata={
                "action": "move_to_mob_room",
                "target_mob": "a goblin sentry",
                "dest": {
                    "room_key": rk_d,
                    "path": [("north", rk_b), ("east", rk_d)],
                },
            },
        )
        orig_plan = self.brain.planner.plan_next_task
        self.brain.planner.plan_next_task = lambda _st: plan
        try:
            self.brain.orchestrator.running = True
            res = asyncio.run(self.brain.orchestrator.step_once())
        finally:
            self.brain.planner.plan_next_task = orig_plan
        outcome = res["outcome"]
        self.assertEqual(outcome["arrived_room_key"], rk_d)
        self.assertFalse(outcome["move_failed"])
        self.assertTrue(outcome["target_present"])
        self.assertEqual(self.brain.db.get_character_state()["room_key"], rk_d)

    def test_05_offline_first_graduation_level_up_reassessment_botstop_and_session_isolation(self) -> None:
        # Offline-first area selection without any Cartobot snapshot
        self.brain.db.update_character_vitals(level=13, room_area="Hobgoblin Keep")
        rec = self.brain.ladder.evaluate_area_progression(
            self.brain.db.get_character_state(),
            learning=self.brain.learning,
            area_readiness=self.brain.area_readiness,
        )
        self.assertTrue(rec["should_switch"])
        self.assertNotEqual(rec["recommended_area"], "Hobgoblin Keep")

        # Level up integration triggers reassessment and clears hunting flee/outlevel locks cleanly
        self.brain.integration.emit("level_up", {"new_level": 14, "previous_level": 13}, source="test")
        rec14 = self.brain.ladder.evaluate_area_progression(
            self.brain.db.get_character_state(),
            learning=self.brain.learning,
            area_readiness=self.brain.area_readiness,
        )
        self.assertEqual(self.brain.db.get_kv("recommended_hunting_area"), rec14.get("recommended_area"))

        # #botstop stops orchestrator cleanly
        self.brain.engage_botstop("#botstop")
        self.assertTrue(self.brain.kill_switch_active)
        self.assertFalse(self.brain.orchestrator.running)

        # Dedicated session isolation: switching to Vaelorik updates session without overwriting Loriska config
        vaelorik_sess = ActiveCharacterSession(
            profile=CharacterProfile(
                profile_id="research",
                name="Vaelorik",
                class_name="Warrior",
                race="Human",
            ),
            credentials=CharacterCredentials("Vaelorik", "test-only-not-real-secret"),
            trusted_players=frozenset(),
        )
        self.brain.use_character_session(vaelorik_sess)
        self.assertEqual(self.brain.session.profile.name, "Vaelorik")


if __name__ == "__main__":
    unittest.main()
