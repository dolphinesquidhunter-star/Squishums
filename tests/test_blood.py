"""Unit & integration tests for Part 2: Vampire & Demon Blood Management."""

from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path

from dod_bot_pkg.blood import BloodConfig, BloodManager
from dod_bot_pkg.bosses import BossEngine
from dod_bot_pkg.combat import CombatActionSpec, CombatEngine
from dod_bot_pkg.command_gate import CommandGate
from dod_bot_pkg.db import BotDatabase
from dod_bot_pkg.equipment import EquipmentManager
from dod_bot_pkg.mapper import WorldMapper
from dod_bot_pkg.planner import TaskPlanner
from dod_bot_pkg.skills import SkillsManager
from dod_bot_pkg.survival import SurvivalPlanner


class FakeClock:
    def __init__(self, start: float = 2000.0) -> None:
        self.t = start

    def __call__(self) -> float:
        return self.t

    def advance(self, sec: float) -> None:
        self.t += sec


class TestBloodManagement(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "blood.db"
        self.report_path = Path(self.tmp.name) / "blood_report.txt"
        self.db = BotDatabase(self.db_path)
        self.clock = FakeClock()

        self.r_start = self.db.upsert_room(100, "Dark Crypt", "Shadow Vault", visited=True)
        self.r_pasture = self.db.upsert_room(101, "Clover Meadow", "Green Pastures", visited=True)
        self.db.upsert_room_exit(
            from_room_key=self.r_start,
            direction="north",
            to_room_key=self.r_pasture,
            to_vnum=101,
            verified=True,
        )
        self.db.upsert_room_exit(
            from_room_key=self.r_pasture,
            direction="south",
            to_room_key=self.r_start,
            to_vnum=100,
            verified=True,
        )

        self.db.update_character_vitals(
            char_name="Dracul",
            race="Vampire",
            class_name="Vampire",
            level=60,
            hp_cur=600,
            hp_max=600,
            resource_type="bp",
            resource_cur=35,
            resource_max=100,
            alignment=-900,
            room_vnum=100,
            room_title="Dark Crypt",
            room_area="Shadow Vault",
            room_key=self.r_start,
        )
        self.db.set_kv("recall_room_key", self.r_start)

        self.db.upsert_skill("Vampire", "Skill", 3, "feed", 95)
        self.db.upsert_skill("Vampire", "Skill", 55, "taedium vitae", 95)
        self.db.upsert_skill("Vampire", "Spell", 20, "bloodburn", 95)
        self.db.upsert_skill("Vampire", "Spell", 30, "hellfire", 95)
        for sk_t, sk_l, sk_n, cat in (
            ("Skill", 3, "feed", "survival"),
            ("Skill", 55, "taedium vitae", "survival"),
            ("Spell", 20, "bloodburn", "combat"),
            ("Spell", 30, "hellfire", "combat"),
        ):
            self.db.upsert_character_skill(
                char_name="Dracul", class_name="Vampire", skill_type=sk_t,
                skill_name=sk_n, unlocked_level=sk_l, current_pct=95, adept_pct=95, category=cat,
            )
        self.db.upsert_help_topic(
            "TAEDIUM VITAE",
            55,
            ["TAEDIUM", "TAEDIUM VITAE"],
            "TAEDIUM VITAE",
            body_plain="Syntax: Taedium <victim>\nSucks life, replenishes some bp and hp. Only usable to initiate battle.",
        )
        self.db.upsert_help_topic(
            "FEED",
            3,
            ["FEED"],
            "FEED",
            body_plain="Syntax: feed <victim>\nDrains blood from an opponent in combat to replenish bp.",
        )

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def _make_stack(self, transport):
        gate = CommandGate(self.db, transport, clock=self.clock)
        surv = SurvivalPlanner(self.db, gate, clock=self.clock, bp_safety_buffer=15)
        blood = BloodManager(
            db=self.db,
            gate=gate,
            survival=surv,
            config=BloodConfig(
                low_bp_pct=0.40,
                target_bp_pct=0.80,
                safety_buffer=15,
                report_path=str(self.report_path),
            ),
            clock=self.clock,
        )
        skills = SkillsManager(self.db, gate, surv, blood=blood)
        bosses = BossEngine(self.db, gate, surv, skills=skills, clock=self.clock, blood=blood)
        combat = CombatEngine(self.db, gate, surv, bosses=bosses, blood=blood, clock=self.clock)
        equip = EquipmentManager(self.db, gate, surv)
        mapper = WorldMapper(self.db, gate, mirror_to_mudlet=False, bosses=bosses, clock=self.clock)
        planner = TaskPlanner(self.db, surv, combat, skills, equip, mapper=mapper, bosses=bosses, blood=blood)
        return gate, surv, blood, skills, bosses, combat, mapper, planner

    def test_low_bp_stops_expensive_spells_and_picks_blood_skill_with_priority(self) -> None:
        sent: list[str] = []

        async def transport(cmd: str) -> list[str]:
            sent.append(cmd)
            if cmd.startswith("taedium "):
                self.db.update_character_vitals(resource_cur=55, hp_cur=600)
                return [
                    "You manage to suck a little life out of your victim.",
                    "<600/600hp 55/100bp 200mv 1000/5000 -900 >[night]",
                ]
            return ["Ok."]

        _, _, blood, skills, _, combat, _, planner = self._make_stack(transport)

        # bp=35 <= low_bp(40): rotation blocks bp-costing spells & planner picks bp_refill over training/quests/hunting
        self.db.upsert_skill("Vampire", "Skill", 10, "parry", 40)
        self.db.update_character_vitals(practice_points=5)
        self.db.set_kv("active_hunt_target", "goblin")
        plan = planner.plan_next_task(self.db.get_character_state())
        self.assertEqual(plan.task_type, "bp_refill")
        self.assertEqual(plan.category, "survival")

        rot = skills.build_combat_rotation()
        self.assertFalse(any("bloodburn" in a.command_template or "hellfire" in a.command_template for a in rot.combat_actions))

        actions = [
            CombatActionSpec("cast 'hellfire' {target}", "hellfire", resource_cost=10),
            CombatActionSpec("kill {target}", "kill", resource_cost=0),
        ]
        res = asyncio.run(combat.run_combat_step("rabbit", actions))
        self.assertEqual(res["outcome"], "refilled_bp")
        self.assertEqual(res["action"], "taedium rabbit")
        self.assertFalse(any("hellfire" in c for c in sent))

    def test_safe_weak_mob_chosen_over_dangerous_and_protected(self) -> None:
        async def noop(_cmd: str) -> list[str]:
            return []

        _, _, blood, _, _, _, _, _ = self._make_stack(noop)
        self.db.upsert_mob_danger_stats(
            mob_name="Lord Dread",
            danger_score=9.5,
            max_burst=80,
            avg_dpr=45.0,
            is_boss=True,
            deaths=1,
        )
        room_mobs = [
            {"name": "HeroPlayer", "is_player": True, "mob_level": 5},
            {"name": "Theodore Dobbins", "mob_level": 5},
            {"name": "a town guard", "mob_level": 5},
            {"name": "a quest clerk", "mob_level": 5},
            {"name": "Lord Dread", "mob_level": 65, "consider": "would kill you easily"},
            {"name": "a level 58 vampire knight", "mob_level": 58, "consider": "even match"},
            {"name": "a plump rabbit", "mob_level": 4, "consider": "You could kill it with your eyes closed!"},
        ]
        choice = blood.select_safe_weak_mob_in_room(room_mobs)
        self.assertIsNotNone(choice)
        self.assertEqual(choice["mob_name"], "a plump rabbit")
        self.assertEqual(choice["keyword"], "rabbit")

    def test_other_characters_blood_gain_is_not_safety_evidence(self) -> None:
        _, _, blood, _, _, _, _, _ = self._make_stack(
            lambda _cmd: asyncio.sleep(0, result=[])
        )
        self.db.record_blood_stat(
            skill="taedium", mob="an unknown cave beast", bp_gain=30,
            area="Shadow Vault", room_key=self.r_start,
        )
        self.db.update_character_vitals(
            char_name="AltHunter", class_name="Warrior", level=20,
        )
        safe, reason = blood.is_safe_weak_mob("an unknown cave beast", char_level=20)
        self.assertFalse(safe)
        self.assertEqual(reason, "level_and_consider_unverified")

        # A low-damage victory recorded for this active identity is valid evidence.
        self.db.insert_combat_log(
            mob_name="an unknown cave beast", room_key=self.r_start,
            room_vnum=100, area="Shadow Vault", actions=["kill"],
            damage_dealt_events=1, damage_taken=12, resource_type="mana",
            resource_used=0, resource_gained=0, time_to_kill_sec=3.0,
            rounds=1, xp_gained=10, result="victory",
        )
        safe, reason = blood.is_safe_weak_mob("an unknown cave beast", char_level=20)
        self.assertTrue(safe, reason)

    def test_blood_farming_learning_is_isolated_by_character_and_class(self) -> None:
        self.db.record_blood_stat(
            skill="taedium", mob="a plump rabbit", bp_gain=25,
            area="Shadow Vault", room_key=self.r_start,
        )
        self.assertEqual(len(self.db.get_blood_stats()), 1)
        self.assertEqual(self.db.get_best_blood_sources()[0]["avg_bp_gain"], 25.0)
        self.assertEqual(self.db.get_blood_skill_summary()[0]["skill"], "taedium")

        self.db.update_character_vitals(char_name="AltHunter", class_name="Warrior", level=20)
        self.assertEqual(self.db.get_blood_stats(), [])
        self.assertEqual(self.db.get_best_blood_sources(), [])
        self.assertEqual(self.db.get_blood_skill_summary(), [])
        self.assertEqual(self.db.get_blood_near_buffer_incidents(), [])

        self.db.record_blood_stat(
            skill="warrior_refill", mob="a field mouse", bp_gain=8,
            area="Green Pastures", room_key=self.r_pasture,
        )
        self.assertEqual([r["mob"] for r in self.db.get_best_blood_sources()], ["a field mouse"])
        self.assertEqual(self.db.get_blood_skill_summary()[0]["skill"], "warrior_refill")
        self.db.update_character_vitals(char_name="Dracul", class_name="Vampire", level=60)
        self.assertEqual([r["mob"] for r in self.db.get_best_blood_sources()], ["a plump rabbit"])

    def test_bp_delta_parsed_after_success_text_and_logged_to_blood_stats(self) -> None:
        async def transport(cmd: str) -> list[str]:
            if cmd.startswith("taedium"):
                self.db.update_character_vitals(resource_cur=58, hp_cur=600)
                return [
                    "You manage to suck a little life out of your victim.",
                    "<600/600hp 58/100bp 200mv 1000/5000 -900 >[night]",
                ]
            return []

        _, _, blood, _, _, _, _, _ = self._make_stack(transport)
        res = asyncio.run(
            blood.execute_blood_skill(mob_name="a plump rabbit", target_kw="rabbit", in_combat=False)
        )
        self.assertTrue(res["ok"])
        self.assertTrue(res["suck_matched"])
        self.assertEqual(res["bp_gain"], 23)  # 58 - 35

        rows = self.db.get_blood_stats()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["skill"], "taedium")
        self.assertEqual(rows[0]["mob"], "a plump rabbit")
        self.assertEqual(rows[0]["bp_gain"], 23)

        report_txt = blood.write_blood_report()
        self.assertIn("taedium", report_txt)
        self.assertIn("a plump rabbit", report_txt)

    def test_no_weak_mob_in_room_travels_to_nearest_weak_mob_area(self) -> None:
        # Current room (100) has no weak mobs; Clover Meadow (101) has a weak mob spawn
        self.db.conn.execute(
            "UPDATE rooms SET mobs_seen_json = ? WHERE room_key = ?",
            (json.dumps(["a city guard"]), self.r_start),
        )
        self.db.upsert_mob(name="a field mouse", mob_level=3, consider_text="no match")
        self.db.conn.execute(
            "INSERT INTO mob_spawns (mob_name, room_key, area, seen_count, last_seen) VALUES (?, ?, ?, 1, 'now')",
            ("a field mouse", self.r_pasture, "Green Pastures"),
        )
        self.db.conn.commit()

        sent: list[str] = []

        async def transport(cmd: str) -> list[str]:
            sent.append(cmd)
            if cmd == "north":
                self.db.update_character_vitals(
                    room_vnum=101,
                    room_title="Clover Meadow",
                    room_area="Green Pastures",
                    room_key=self.r_pasture,
                )
                return [
                    "Clover Meadow",
                    "Soft clover sways in the breeze.",
                    "[Exits: south]",
                    "a field mouse nibbles grass here.",
                ]
            if cmd.startswith("taedium"):
                cur = int(self.db.get_character_state()["resource_cur"])
                nxt = min(100, cur + 30)
                self.db.update_character_vitals(resource_cur=nxt)
                return [
                    "You manage to suck a little life out of your victim.",
                    f"<600/600hp {nxt}/100bp 200mv 1000/5000 -900 >[night]",
                ]
            return []

        _, _, blood, _, _, combat, mapper, _ = self._make_stack(transport)
        res = asyncio.run(blood.run_bp_refill_cycle(mapper=mapper, combat=combat))
        self.assertTrue(res["refilled"])
        self.assertIn("north", sent)
        self.assertEqual(res["traveled_to"], "Green Pastures")
        self.assertGreaterEqual(int(self.db.get_character_state()["resource_cur"]), 80)

    def test_boss_refused_below_target_bp_and_allowed_at_target(self) -> None:
        self.db.upsert_room_exit(
            from_room_key=self.r_start,
            direction="east",
            to_room_key="102::Sanctum::Shadow Vault",
            to_vnum=102,
            verified=True,
        )
        self.db.upsert_mob(name="Shadow Overlord", consider_text="much tougher than you", mob_level=70)
        self.db.upsert_mob_danger_stats(
            mob_name="Shadow Overlord",
            danger_score=8.0,
            max_burst=40,
            avg_dpr=25.0,
            is_boss=True,
        )
        self.db.upsert_consumable(
            item_key="heal_pot",
            item_name="Crimson Potion",
            keyword="crimson",
            item_type="potion",
            role="healing",
            effects=["heal"],
            count=2,
            identified=True,
        )

        async def noop(_cmd: str) -> list[str]:
            return []

        _, _, _, _, bosses, _, _, _ = self._make_stack(noop)

        # bp=65 < target_bp(80) -> refused even though 65 > safety_buffer + 30 (45)!
        self.db.update_character_vitals(resource_cur=65, resource_max=100, hp_cur=600, hp_max=600)
        rd_low = bosses.check_readiness("Shadow Overlord", target_room_key=self.r_start)
        self.assertFalse(rd_low["ready"])
        self.assertIn("bp_below_target", rd_low["failed_checks"])

        # bp=82 >= 80 -> resource check passes
        self.db.update_character_vitals(resource_cur=82, resource_max=100)
        rd_ok = bosses.check_readiness("Shadow Overlord", target_room_key=self.r_start)
        self.assertNotIn("bp_below_target", rd_ok["failed_checks"])

    def test_taedium_only_at_fight_start_never_in_combat_and_refusal_handled(self) -> None:
        sent: list[str] = []

        async def transport(cmd: str) -> list[str]:
            sent.append(cmd)
            if cmd.startswith("taedium"):
                return ["You cannot do that while you are already fighting!"]
            if cmd.startswith("feed"):
                self.db.update_character_vitals(resource_cur=50)
                return [
                    "You sink your fangs into goblin and drink deeply!",
                    "<600/600hp 50/100bp 200mv 1000/5000 -900 >[night]",
                ]
            return ["Your slash hits a goblin!"]

        gate, _, blood, _, _, combat, _, _ = self._make_stack(transport)

        # Start fight -> combat.active_fight is set (in_combat=True)
        combat._ensure_fight("a goblin", "goblin")
        self.db.update_character_vitals(in_combat=1, resource_cur=60)

        # Even if caller passes taedium + kill, CombatEngine MUST NOT send taedium while already fighting
        actions = [
            CombatActionSpec("taedium {target}", "taedium", resource_cost=0),
            CombatActionSpec("kill {target}", "kill", resource_cost=0),
        ]
        res = asyncio.run(combat.run_combat_step("goblin", actions))
        self.assertEqual(res["action"], "kill goblin")
        self.assertFalse(any("taedium" in c for c in sent))

        # Direct call to build_blood_command in combat blocks taedium too
        self.assertIsNone(blood.build_blood_command("taedium", "goblin", in_combat=True))
        self.assertEqual(blood.build_blood_command("taedium", "goblin", in_combat=False), "taedium goblin")

        # If server refuses taedium as already fighting, it marks refused + records failure in CommandGate
        exec_res = asyncio.run(
            blood.execute_blood_skill(mob_name="a goblin", target_kw="goblin", in_combat=False, prefer_initiate=True)
        )
        self.assertFalse(exec_res["ok"])
        self.assertEqual(exec_res["reason"], "combat_refusal")
        self.assertTrue(blood._taedium_refused_in_combat)
        self.assertGreaterEqual(gate.failure_count_for("blood:taedium:goblin"), 1)

    def test_feed_used_mid_fight_below_buffer_and_never_sends_tae(self) -> None:
        sent: list[str] = []

        async def transport(cmd: str) -> list[str]:
            sent.append(cmd)
            if cmd.startswith("feed "):
                self.db.update_character_vitals(resource_cur=38)
                return [
                    "You manage to suck a little life out of your victim.",
                    "<500/600hp 38/100bp 200mv 1000/5000 -900 >[night]",
                ]
            return ["Your slash hits a goblin!"]

        _, _, blood, skills, _, combat, _, _ = self._make_stack(transport)

        # Simulate active combat with bp=12 < safety_buffer(15)
        combat._ensure_fight("a goblin", "goblin")
        self.db.update_character_vitals(in_combat=1, hp_cur=500, hp_max=600, resource_cur=12, resource_max=100)

        # Must pick mid-fight `feed` (NEVER `taedium`, NEVER `tae`)
        actions = [
            CombatActionSpec("tae {target}", "tae", resource_cost=0),
            CombatActionSpec("cast 'bloodburn' {target}", "bloodburn", resource_cost=10),
            CombatActionSpec("kill {target}", "kill", resource_cost=0),
        ]
        res = asyncio.run(combat.run_combat_step("goblin", actions))
        self.assertEqual(res["outcome"], "refilled_bp")
        self.assertEqual(res["action"], "feed goblin")
        self.assertFalse(any(c.strip().lower().startswith("tae ") or c.strip().lower() == "tae" for c in sent))
        self.assertFalse(any("taedium" in c for c in sent))

        # Direct sanitize check & SkillsManager filter for Mudlet alias `tae`
        with self.assertRaises(ValueError):
            BloodManager.sanitize_command("tae rabbit")
        self.db.upsert_skill("Vampire", "Skill", 5, "tae", 95)
        rot = skills.build_combat_rotation()
        self.assertFalse(any("tae" == a.command_template.split()[0].lower() for a in rot.combat_actions))

        # If bp keeps falling <= buffer and incoming burst threatens HP -> flee
        combat.active_fight.max_burst = 100
        self.db.update_character_vitals(hp_cur=220, hp_max=600, resource_cur=14, resource_max=100)
        flee_now, flee_reason = combat.should_flee()
        self.assertTrue(flee_now)
        self.assertIn("bp_falling", str(flee_reason))


if __name__ == "__main__":
    unittest.main()
