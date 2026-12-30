from __future__ import annotations

import asyncio
import math
import tempfile
import unittest
from pathlib import Path

from dod_bot_pkg.bosses import BossEngine
from dod_bot_pkg.catalogue import CatalogueManager
from dod_bot_pkg.combat import CombatActionSpec, CombatEngine
from dod_bot_pkg.command_gate import CommandGate
from dod_bot_pkg.db import BotDatabase
from dod_bot_pkg.mapper import WorldMapper, find_shortest_path
from dod_bot_pkg.parser import StreamParser
from dod_bot_pkg.planner import TaskPlanner
from dod_bot_pkg.skills import SkillsManager
from dod_bot_pkg.survival import SurvivalPlanner
from dod_bot_pkg.equipment import EquipmentManager


class TestGorstalYigosAndAnkhegHazard(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = str(Path(self._tmp.name) / "ankheg.db")
        self.db = BotDatabase(self.db_path)

        # Build Hobgoblin Keep layout:
        # 1730 (Recall) -> north -> 1733 (Keep Approach) -> north -> 1734 (Yigos's Lair)
        # 1734 -> east -> 1735 (Ankheg Nest)
        # 1734 -> north -> 1736 (Deeper Keep Hall)
        self.r_recall = self.db.upsert_room(1730, "Temple of Hilorex", "Hilorex", visited=True)
        self.r_approach = self.db.upsert_room(1733, "Hobgoblin Guardpost", "Hobgoblin Keep", visited=True)
        self.r_yigos = self.db.upsert_room(
            1734,
            "Yigos's Chamber",
            "Hobgoblin Keep",
            mobs_seen=["Yigos"],
            visited=True,
        )
        self.r_ankheg = self.db.upsert_room(1735, "Dark Burrow", "Hobgoblin Keep", visited=False)
        self.r_deeper = self.db.upsert_room(1736, "Inner Keep", "Hobgoblin Keep", visited=False)

        self.db.upsert_room_exit(self.r_recall, "north", to_room_key=self.r_approach, to_vnum=1733, verified=True)
        self.db.upsert_room_exit(self.r_approach, "south", to_room_key=self.r_recall, to_vnum=1730, verified=True)
        self.db.upsert_room_exit(self.r_approach, "north", to_room_key=self.r_yigos, to_vnum=1734, verified=True)
        self.db.upsert_room_exit(self.r_yigos, "south", to_room_key=self.r_approach, to_vnum=1733, verified=True)
        self.db.upsert_room_exit(self.r_yigos, "east", to_room_key=self.r_ankheg, to_vnum=1735, verified=True)
        self.db.upsert_room_exit(self.r_ankheg, "west", to_room_key=self.r_yigos, to_vnum=1734, verified=True)
        self.db.upsert_room_exit(self.r_yigos, "north", to_room_key=self.r_deeper, to_vnum=1736, verified=True)

        self.db.set_kv("recall_room_key", self.r_recall)
        self.db.update_character_vitals(
            char_name="Moomo",
            class_name="Mage",
            level=5,
            hp_cur=80,
            hp_max=80,
            resource_type="mana",
            resource_cur=150,
            resource_max=150,
            mv_cur=100,
            mv_max=100,
            room_vnum=1733,
            room_title="Hobgoblin Guardpost",
            room_area="Hobgoblin Keep",
            room_key=self.r_approach,
        )

    def tearDown(self) -> None:
        self.db.close()
        self._tmp.cleanup()

    def test_gorstal_and_yigos_are_not_aggressive_on_ready_to_attack_description(self) -> None:
        gate = CommandGate(self.db, lambda _c: asyncio.sleep(0, result=[]))
        surv = SurvivalPlanner(self.db, gate)
        cat = CatalogueManager(self.db, gate, surv)
        combat = CombatEngine(self.db, gate, surv, cat)

        combat.feed_line("Gorstal stands here, ready to attack.")
        combat.feed_line("Yigos stands here, ready to attack.")
        self.assertIsNone(combat.active_fight)
        self.assertFalse(bool(self.db.get_character_state().get("in_combat")))

        # Verify both are explicitly recorded non-aggro and Yigos room has no aggro_on_entry
        g_row = self.db.conn.execute("SELECT aggro FROM mobs WHERE LOWER(name) LIKE '%gorstal%'").fetchone()
        y_row = self.db.conn.execute("SELECT aggro FROM mobs WHERE LOWER(name) LIKE '%yigos%'").fetchone()
        self.assertEqual(g_row["aggro"], 0)
        self.assertEqual(y_row["aggro"], 0)
        self.assertEqual(self.db.get_room(self.r_yigos)["aggro_on_entry"], 0)

    def test_yigos_east_exit_forbidden_below_level_25_and_backtrack_only_explore(self) -> None:
        # Pathfinding from Yigos's room to Ankheg's room is forbidden below level 25
        self.assertIsNone(
            find_shortest_path(self.db, self.r_yigos, self.r_ankheg, char_level=5, ankheg_min_level=25)
        )
        # Allowed once >= 25 (when Ankheg room isn't marked aggro_on_entry)
        p25 = find_shortest_path(self.db, self.r_yigos, self.r_ankheg, char_level=25, ankheg_min_level=25)
        self.assertIsNotNone(p25)
        self.assertEqual(p25[0][0], "east")

        # Explore inside Yigos's room only backtracks through entry direction ("south"), never east or north
        sent: list[str] = []

        async def fake_transport(cmd: str) -> list[str]:
            sent.append(cmd)
            if cmd == "north":
                return [
                    "Yigos's Chamber",
                    "A heavy stone room.",
                    "Exits: north east south.",
                    "<80/80hp 150/150mana 99/100mv Room: <#1734> ] >",
                ]
            if cmd == "south":
                return [
                    "Hobgoblin Guardpost",
                    "A guardpost.",
                    "Exits: north south.",
                    "<80/80hp 150/150mana 98/100mv Room: <#1733> ] >",
                ]
            return []

        # Use standard prompt formatting so mapper.step_move parses prompt & look
        async def fake_transport_prompt(cmd: str) -> list[str]:
            sent.append(cmd)
            if cmd == "north":
                self.db.update_character_vitals(room_vnum=1734)
                return [
                    "Yigos's Chamber",
                    "A heavy stone room.",
                    "[Exits: north east south]",
                    "[80/80hp 150/150mana 99/100mv Room: <#1734> ] >",
                ]
            if cmd == "south":
                self.db.update_character_vitals(room_vnum=1733)
                return [
                    "Hobgoblin Guardpost",
                    "A guardpost.",
                    "[Exits: north south]",
                    "[80/80hp 150/150mana 98/100mv Room: <#1733> ] >",
                ]
            return []

        gate = CommandGate(self.db, fake_transport_prompt)
        mapper = WorldMapper(self.db, gate, mirror_to_mudlet=False, ankheg_min_level=25)

        async def run() -> tuple[bool, int]:
            ok, _ = await mapper.step_move("north", expected_to_key=self.r_yigos)
            steps = await mapper.explore(max_steps=1)
            return ok, steps

        ok, steps = asyncio.run(run())
        self.assertTrue(ok)
        self.assertEqual(steps, 1)
        # First step entered north, explore ONLY backtracked south (never east or north to inner keep)
        self.assertEqual(sent, ["north", "south"])

    def test_random_flee_forbidden_in_yigos_room_or_near_ankheg(self) -> None:
        # Mark Ankheg room dangerous & seed help flee with random escape warning
        self.db.flag_room_aggro_on_entry(self.r_ankheg, "Ankheg", mob_level=17)
        self.db.upsert_help_topic(
            primary_keyword="FLEE",
            min_level=0,
            aliases=["FLEE"],
            keywords_raw="FLEE",
            body_raw_ansi="FLEE sends you in a random direction out of combat.",
            body_plain="FLEE sends you in a random direction out of combat.",
        )
        self.db.upsert_help_topic(
            primary_keyword="WIMPY",
            min_level=0,
            aliases=["WIMPY"],
            keywords_raw="WIMPY",
            body_raw_ansi="WIMPY sets automatic flee.",
            body_plain="WIMPY sets automatic flee.",
        )
        self.db.update_character_vitals(
            room_key=self.r_yigos,
            room_vnum=1734,
            hp_cur=15,
            hp_max=100,
            in_combat=1,
        )

        sent: list[str] = []

        async def fake_transport(cmd: str) -> list[str]:
            sent.append(cmd)
            if cmd == "recall":
                return ["You recall to safety!"]
            return []

        gate = CommandGate(self.db, fake_transport)
        surv = SurvivalPlanner(self.db, gate)
        cat = CatalogueManager(self.db, gate, surv)
        bosses = BossEngine(self.db, gate, surv)
        combat = CombatEngine(self.db, gate, surv, cat, bosses=bosses)
        combat._ensure_fight("Yigos", "yigos")

        actions = [CombatActionSpec("kill {target}", "kill")]
        res = asyncio.run(combat.run_combat_step("yigos", actions))
        self.assertNotIn("flee", sent)
        self.assertEqual(res["action"], "recall")
        self.assertEqual(res["outcome"], "recalled_instead_of_flee")

    def test_unrecoverable_corpse_cost_inf_without_supplicate_and_skips_walk(self) -> None:
        self.db.flag_room_aggro_on_entry(self.r_ankheg, "Ankheg", mob_level=17)
        self.db.upsert_help_topic("RECALL", 0, ["RECALL"], "RECALL", "Recall returns you home.", "Recall returns you home.")
        # No supplicate available
        self.db.upsert_help_topic("SUPPLICATE", 0, ["SUPPLICATE"], "SUPPLICATE", "Not available to mortals here.", "Not available to mortals here.")

        sent: list[str] = []

        async def fake_transport(cmd: str) -> list[str]:
            sent.append(cmd)
            return []

        gate = CommandGate(self.db, fake_transport)
        surv = SurvivalPlanner(self.db, gate)

        self.assertEqual(surv.corpse_run_cost(self.r_ankheg, self.r_recall), math.inf)
        self.assertEqual(surv.corpse_run_cost(self.r_yigos, self.r_recall), math.inf)

        surv.start_corpse_timer(room_vnum=1735, room_key=self.r_ankheg)
        res = asyncio.run(surv.recover_corpse(self.r_ankheg, self.r_recall))
        self.assertEqual(res["outcome"], "unrecoverable")
        self.assertEqual(sent, [])  # Never walked into Ankheg room!

    def test_yigos_readiness_requires_4x_burst_and_full_resource(self) -> None:
        self.db.upsert_mob("Yigos", aggro=False, mob_level=8)
        self.db.upsert_mob_danger_stats(
            mob_name="Yigos", danger_score=3.0, max_burst=25, avg_dpr=18.0, special_attacks=[], deaths=0, flees=0, is_boss=False
        )
        self.db.upsert_skill("Mage", "spell", 1, "cure light", 75)
        self.db.upsert_character_skill(
            char_name="Moomo", class_name="Mage", skill_type="spell",
            skill_name="cure light", unlocked_level=1, current_pct=75, adept_pct=75, category="survival",
        )
        self.db.update_character_vitals(
            level=5, hp_cur=90, hp_max=100, resource_type="mana", resource_cur=140, resource_max=150, practice_points=0, room_key=self.r_yigos
        )
        gate = CommandGate(self.db, lambda _c: asyncio.sleep(0, result=[]))
        surv = SurvivalPlanner(self.db, gate)
        skills = SkillsManager(self.db, gate, surv)
        eq = EquipmentManager(self.db, gate, surv)
        cat = CatalogueManager(self.db, gate, surv)
        combat = CombatEngine(self.db, gate, surv, cat)
        bosses = BossEngine(self.db, gate, surv, skills=skills)
        planner = TaskPlanner(self.db, surv, combat, skills, eq, bosses=bosses)

        # Missing both 4*25=100 HP and full 150/150 mana
        rd_fail = bosses.check_readiness("Yigos", target_room_key=self.r_yigos)
        self.assertFalse(rd_fail["ready"])
        self.assertIn("hp_below_4x_burst", rd_fail["failed_checks"])
        self.assertIn("resource_not_full", rd_fail["failed_checks"])

        self.db.set_kv("active_hunt_target", "Yigos")
        task = planner.plan_next_task(self.db.get_character_state())
        self.assertNotEqual(task.task_type, "hunting")

        # Now full 100/100 HP (>= 4*25) and full 150/150 mana
        self.db.update_character_vitals(hp_cur=100, hp_max=100, resource_cur=150, resource_max=150)
        rd_ok = bosses.check_readiness("Yigos", target_room_key=self.r_yigos)
        self.assertTrue(rd_ok["ready"])
        task_ok = planner.plan_next_task(self.db.get_character_state())
        self.assertEqual(task_ok.task_type, "hunting")

    def test_entry_aggro_detected_in_one_round_and_help_level_17_captured(self) -> None:
        self.db.upsert_help_topic(
            "START",
            0,
            ["START"],
            "START",
            "Hobgoblin Keep mobs:\nAnkheg: 17, Adventurer's: 2",
            "Hobgoblin Keep mobs:\nAnkheg: 17, Adventurer's: 2",
        )
        # Simulate moving east from Yigos's room into Dark Burrow (#1735)
        async def fake_transport(cmd: str) -> list[str]:
            if cmd == "east":
                self.db.update_character_vitals(room_vnum=1735)
                return [
                    "Dark Burrow",
                    "You smell damp earth.",
                    "[Exits: west]",
                    "[80/80hp 150/150mana 99/100mv Room: <#1735> ] >",
                ]
            return []

        gate = CommandGate(self.db, fake_transport)
        surv = SurvivalPlanner(self.db, gate)
        cat = CatalogueManager(self.db, gate, surv)
        combat = CombatEngine(self.db, gate, surv, cat)
        mapper = WorldMapper(self.db, gate, mirror_to_mudlet=False, ankheg_min_level=25)

        # Allow entering #1735 initially before it's discovered (say level 25+ char or direct move)
        self.db.update_character_vitals(room_key=self.r_yigos, room_vnum=1734, level=25)
        mapper.current_room_key = self.r_yigos
        ok, new_key = asyncio.run(mapper.step_move("east", expected_to_key=self.r_ankheg))
        self.assertTrue(ok)
        self.assertEqual(new_key, self.r_ankheg)

        # Mob attacks immediately within 1 round of room entry
        combat.feed_line("Ankheg's bite mauls you.")
        r = self.db.get_room(self.r_ankheg)
        self.assertEqual(r["aggro_on_entry"], 1)
        self.assertEqual(r["aggro_mob_name"], "Ankheg")
        self.assertEqual(r["aggro_mob_level"], 17)
        self.assertEqual(r["dangerous"], 1)

        # Pathfinding now avoids Dark Burrow
        self.assertIsNone(
            find_shortest_path(self.db, self.r_approach, self.r_ankheg, avoid_dangerous=True, char_level=25)
        )

    def test_ankheg_farming_requires_level_30_readiness_and_no_xp_penalty(self) -> None:
        self.db.flag_room_aggro_on_entry(self.r_ankheg, "Ankheg", mob_level=17)
        self.db.upsert_mob("Ankheg", aggro=True, mob_level=17)
        self.db.upsert_mob_danger_stats(
            mob_name="Ankheg", danger_score=4.5, max_burst=50, avg_dpr=35.0, special_attacks=[], deaths=0, flees=0, is_boss=False
        )
        self.db.upsert_skill("Mage", "spell", 1, "cure critical", 85)
        self.db.upsert_character_skill(
            char_name="Moomo", class_name="Mage", skill_type="spell",
            skill_name="cure critical", unlocked_level=1, current_pct=85, adept_pct=85, category="survival",
        )

        gate = CommandGate(self.db, lambda _c: asyncio.sleep(0, result=[]))
        surv = SurvivalPlanner(self.db, gate)
        skills = SkillsManager(self.db, gate, surv)
        bosses = BossEngine(self.db, gate, surv, skills=skills, ankheg_farm_min_level=30)

        # Level 29 -> blocked
        self.db.update_character_vitals(level=29, hp_cur=300, hp_max=300, resource_type="mana", resource_cur=250, resource_max=250)
        ok29, _ = bosses.can_farm_ankheg()
        self.assertFalse(ok29)

        # Level 30 with readiness + good XP -> allowed
        self.db.update_character_vitals(level=30, hp_cur=300, hp_max=300, resource_type="mana", resource_cur=250, resource_max=250)
        self.db.record_kill("Ankheg", self.r_ankheg, 1735, "Hobgoblin Keep", xp_gained=1200)
        self.db.record_kill("Ankheg", self.r_ankheg, 1735, "Hobgoblin Keep", xp_gained=1150)
        ok30, _ = bosses.can_farm_ankheg()
        self.assertTrue(ok30)
        self.assertTrue(bosses.is_room_safe_to_enter(self.r_ankheg)[0])

        # Repeat-kill XP penalty triggers -> farming blocked again
        self.db.record_kill("Ankheg", self.r_ankheg, 1735, "Hobgoblin Keep", xp_gained=200)
        ok_pen, why_pen = bosses.can_farm_ankheg()
        self.assertFalse(ok_pen)
        self.assertIn("xp_penalty", why_pen)

        # Adaptive farm readiness must not treat missing resource maxima or
        # an unknown target room as safe defaults.
        uncertain = dict(self.db.get_character_state())
        uncertain["resource_max"] = 0
        uncertain["resource_cur"] = 0
        readiness = bosses.evaluate_ankheg_farm_readiness(
            min_heals=0,
            accept_corpse_risk=True,
            player_state=uncertain,
            target_room_key=None,
        )
        self.assertIn("resource_max_unknown", readiness["failed_checks"])
        self.assertIn("target_room_unknown", readiness["failed_checks"])

        uncertain_hp = dict(self.db.get_character_state())
        uncertain_hp["hp_max"] = 0
        hp_readiness = bosses.evaluate_ankheg_farm_readiness(
            min_heals=0,
            accept_corpse_risk=True,
            player_state=uncertain_hp,
            target_room_key=self.r_ankheg,
        )
        self.assertIn("hp_max_unknown", hp_readiness["failed_checks"])

        missing_room = bosses.evaluate_ankheg_farm_readiness(
            min_heals=0,
            accept_corpse_risk=True,
            player_state=self.db.get_character_state(),
            target_room_key="not-a-real-room",
        )
        self.assertIn("target_room_missing", missing_room["failed_checks"])


    def test_ankheg_farm_refuses_unverified_direct_transport_movement(self) -> None:
        sent: list[str] = []

        async def transport(command: str) -> list[str]:
            sent.append(command)
            return ["Ok."]

        gate = CommandGate(self.db, transport)
        surv = SurvivalPlanner(self.db, gate)
        bosses = BossEngine(self.db, gate, surv)

        result = asyncio.run(
            bosses.run_ankheg_farm_cycle(
                combat_fn=lambda: {"outcome": "victory"},
                target_room_key=self.r_ankheg,
                mapper=None,
            )
        )
        self.assertFalse(result["ran"])
        self.assertEqual(result["stop_reason"], "verified_mapper_required")
        self.assertEqual(sent, [])


    def test_ankheg_farm_stops_when_healing_is_not_verified_by_combat_callback(self) -> None:
        self.db.update_character_vitals(
            level=18, hp_cur=80, hp_max=80,
            resource_type="mana", resource_cur=150, resource_max=150,
            room_key=self.r_approach, room_vnum=1733,
        )
        gate = CommandGate(self.db, lambda _cmd: asyncio.sleep(0, result=["Ok."]))
        surv = SurvivalPlanner(self.db, gate)
        bosses = BossEngine(self.db, gate, surv)
        bosses.decide_survival_action = lambda **_kwargs: {"action": "heal"}  # type: ignore[method-assign]

        class ConfirmingMapper:
            async def step_move(_self, direction: str) -> tuple[bool, str]:
                if direction == "east":
                    self.db.update_character_vitals(room_key=self.r_ankheg, room_vnum=1735)
                    return True, "entered"
                if direction == "west":
                    self.db.update_character_vitals(room_key=self.r_approach, room_vnum=1733)
                    return True, "exited"
                return False, "unknown_direction"

        result = asyncio.run(
            bosses.run_ankheg_farm_cycle(
                combat_fn=lambda: {"outcome": "victory", "xp": 100},
                enter_cmd="east",
                exit_cmd="west",
                mapper=ConfirmingMapper(),
                min_heals=0,
                max_kills=1,
                accept_corpse_risk=True,
                target_room_key=self.r_ankheg,
            )
        )
        self.assertTrue(result["ran"])
        self.assertEqual(result["kills"], 0)
        self.assertEqual(result["outcome"], "survival_action_unverified")
        self.assertEqual(result["stop_reason"], "heal_not_verified_by_combat_callback")


    def test_unknown_hp_max_does_not_trigger_percentage_based_panic_flee(self) -> None:
        self.db.update_character_vitals(hp_cur=20, hp_max=0)
        gate = CommandGate(self.db, lambda _cmd: asyncio.sleep(0, result=["Ok."]))
        surv = SurvivalPlanner(self.db, gate)
        bosses = BossEngine(self.db, gate, surv)
        decision = bosses.decide_survival_action(allow_flee=True)
        self.assertEqual(decision["action"], "fight")
        self.assertEqual(decision["hp_pct"], 1.0)


if __name__ == "__main__":
    unittest.main()
