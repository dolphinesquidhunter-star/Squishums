"""Offline replay & unit tests for Part 2 Boss & Hard-Content Engine."""

from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path

from dod_bot_pkg.bosses import BossEngine
from dod_bot_pkg.catalogue import CatalogueManager
from dod_bot_pkg.combat import CombatActionSpec, CombatEngine
from dod_bot_pkg.command_gate import CommandGate
from dod_bot_pkg.db import BotDatabase
from dod_bot_pkg.equipment import EquipmentManager
from dod_bot_pkg.mapper import WorldMapper, find_shortest_path
from dod_bot_pkg.planner import TaskPlanner
from dod_bot_pkg.skills import SkillsManager
from dod_bot_pkg.survival import SurvivalPlanner


class FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, sec: float) -> None:
        self.now += sec


class TestBossEnginePart2(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "test.db"
        self.db = BotDatabase(self.db_path)
        self.clock = FakeClock()

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def _seed_rating_and_catalog(self) -> None:
        for word, rank in (("Easy", 1), ("Moderate", 2), ("Difficult", 3), ("Deadly", 5)):
            self.db.upsert_rating_scale(rating_word=word, numeric_rank=rank, category="Mobiles")
        self.db.upsert_quest_catalog_entry(
            title="Lair of Ignis",
            keyword="IGNIS",
            story_text="The volcano dragon rules Dragon Spire.",
            suggested_level="50",
            difficulty="Deadly",
            quest_points_rating="High",
            mobiles_rating="Deadly",
            puzzle_rating=None,
            puzzle_note=None,
            overall_rating="Deadly",
            equipment_rating="Legendary",
            equipment_note=None,
            raw_text="Suggested Level : 50\nMobiles : Deadly\nOverall : Deadly\n",
        )

    def test_max_burst_and_special_attacks_detected_from_saved_log(self) -> None:
        self._seed_rating_and_catalog()
        r_lair = self.db.upsert_room(500, "Volcanic Heart", "Dragon Spire", visited=True)
        self.db.update_character_vitals(
            char_name="Kael",
            class_name="Warrior",
            level=30,
            hp_cur=300,
            hp_max=300,
            resource_type="m",
            resource_cur=100,
            resource_max=100,
            room_vnum=500,
            room_area="Dragon Spire",
            room_key=r_lair,
        )
        self.db.upsert_mob(
            name="the Ancient Red Dragon",
            consider_text="the Ancient Red Dragon is a lot tougher than you (level 50).",
            mob_level=50,
        )

        sent: list[str] = []

        async def transport(cmd: str) -> list[str]:
            sent.append(cmd)
            return []

        gate = CommandGate(self.db, transport, clock=self.clock)
        surv = SurvivalPlanner(self.db, gate, clock=self.clock)
        bosses = BossEngine(self.db, gate, surv, clock=self.clock)
        combat = CombatEngine(self.db, gate, surv, bosses=bosses, clock=self.clock)

        saved_log = [
            "Your slash decimates the Ancient Red Dragon!",
            "<300/300hp 100/100m 100mv 100/1000 0 >[excellent]",
            "the Ancient Red Dragon's claw mauls you.",
            "<265/300hp 100/100m 100mv 100/1000 0 >[excellent]",
            "the Ancient Red Dragon breathes a cone of searing fire!",
            "<155/300hp 100/100m 100mv 100/1000 0 >[pretty hurt]",
            "You flee from combat! You lose 25 experience points.",
        ]
        combat.replay_lines(saved_log)

        fights = self.db.get_boss_fights("the Ancient Red Dragon")
        self.assertEqual(len(fights), 1)
        self.assertEqual(fights[0]["max_burst"], 110)
        self.assertIn("breathes a cone of searing fire", fights[0]["special_attacks_json"])
        self.assertEqual(fights[0]["outcome"], "fled")

        danger = bosses.compute_mob_danger("the Ancient Red Dragon", area="Dragon Spire")
        self.assertTrue(danger.is_boss_or_hard)
        self.assertTrue(danger.far_stronger)
        self.assertEqual(danger.expected_burst, 110)
        self.assertTrue(any("area_mobiles:Deadly" in r for r in danger.reasons))

    def test_boss_readiness_block_cache_is_class_scoped(self) -> None:
        self.db.update_character_vitals(char_name="Kael", class_name="Warrior", level=30)
        warrior_block = {"mob_name": "a test dragon", "reasons": ["gear"], "ts": 1}
        self.db.set_class_kv("boss_readiness_blocked", warrior_block)
        self.db.update_character_vitals(class_name="Ranger", level=1)
        self.assertIsNone(self.db.get_class_kv("boss_readiness_blocked"))
        ranger_block = {"mob_name": "a test dragon", "reasons": ["level"], "ts": 2}
        self.db.set_class_kv("boss_readiness_blocked", ranger_block)
        self.db.update_character_vitals(class_name="Warrior", level=30)
        self.assertEqual(self.db.get_class_kv("boss_readiness_blocked"), warrior_block)

    def test_shared_mob_counters_do_not_change_personal_kill_level(self) -> None:
        self.db.update_character_vitals(
            char_name="Kael", class_name="Warrior", level=30, hp_cur=300, hp_max=300
        )
        self.db.upsert_mob(
            name="a test dragon",
            mob_level=20,
            consider_text="a test dragon is about your level.",
        )
        # Simulate substantial aggregate outcomes written by another character
        # or imported historical data, including a derived global kill_level.
        self.db.update_mob_combat_history(
            "a test dragon", wins_delta=30, flees_delta=20, deaths_delta=10, kill_level=40
        )
        bosses = BossEngine(self.db, None, None, clock=self.clock)
        self.assertEqual(bosses.compute_effective_mob_kill_level("a test dragon"), 20)
        danger = bosses.compute_mob_danger("a test dragon", area="Unknown Area")
        self.assertEqual(danger.deaths, 0)
        self.assertEqual(danger.flees, 0)
        self.assertEqual(danger.victories, 0)

        # A personal death changes only this character/class's computed level.
        self.db.insert_boss_fight(
            mob_name="a test dragon", outcome="death", clock_ts=1_750_000_000.0,
            player_level=30, player_max_hp=300, gear_score=100.0,
            max_burst=0, round_damages=[], rounds=1,
        )
        self.assertEqual(bosses.compute_effective_mob_kill_level("a test dragon"), 22)
        self.db.update_character_vitals(class_name="Ranger", level=1)
        self.assertEqual(bosses.compute_effective_mob_kill_level("a test dragon"), 20)

    def test_ankheg_xp_measurement_does_not_cross_character_class(self) -> None:
        async def transport(_cmd: str) -> list[str]:
            return []

        self.db.update_character_vitals(
            char_name="Kael", class_name="Warrior", level=30, hp_cur=300, hp_max=300
        )
        self.db.record_kill("Ankheg", None, None, "Dragon Spire", xp_gained=700, time_to_kill_sec=12.0)
        self.db.insert_farm_stat(
            mob_name="Ankheg", char_class="Warrior", char_level=30, kills=2,
            xp_gained=1400, duration_sec=60, hp_lost=80, heals_used=1,
        )
        gate = CommandGate(self.db, transport, clock=self.clock)
        survival = SurvivalPlanner(self.db, gate, clock=self.clock)
        bosses = BossEngine(self.db, gate, survival, clock=self.clock)
        self.assertEqual(bosses.measure_ankheg_xp_per_kill(), 700.0)
        self.db.set_class_kv("ankheg_farm_window", {"min_level": 32, "max_level": 38})
        self.assertEqual(bosses.get_ankheg_farm_window(), (32, 38))

        self.db.update_character_vitals(char_name="Kael", class_name="Ranger", level=30)
        self.assertIsNone(bosses.measure_ankheg_xp_per_kill())
        self.assertEqual(self.db.get_farm_stats("Ankheg"), [])
        self.assertEqual(
            bosses.get_ankheg_farm_window(),
            (bosses.ankheg_farm_window_min, bosses.ankheg_farm_window_max),
        )

    def test_combat_history_isolated_by_character_and_class(self) -> None:
        self.db.update_character_vitals(
            char_name="Kael", class_name="Warrior", level=30, hp_cur=300, hp_max=300
        )
        self.db.record_mob_encounter(
            mob_name="a red dragon", outcome="death", player_level=30,
            max_burst=110, avg_dpr=55.0, special_attacks=["fire breath"],
        )
        self.db.insert_boss_fight(
            mob_name="a red dragon", outcome="death", clock_ts=1_750_000_000.0,
            player_level=30, player_max_hp=300, gear_score=100.0,
            max_burst=110, round_damages=[110], rounds=1,
        )
        self.assertEqual(len(self.db.get_mob_encounters("a red dragon")), 1)
        self.assertEqual(len(self.db.get_boss_fights("a red dragon")), 1)
        self.assertIsNotNone(self.db.get_latest_loss_for_mob("a red dragon"))

        # Same character, different class after remort: first-class experience is not inherited.
        self.db.update_character_vitals(char_name="Kael", class_name="Ranger", level=1)
        self.assertEqual(self.db.get_mob_encounters("a red dragon"), [])
        self.assertEqual(self.db.get_boss_fights("a red dragon"), [])
        self.assertIsNone(self.db.get_latest_loss_for_mob("a red dragon"))
        profile = self.db.get_mob_combat_profile("a red dragon", player_level=1, gear_score=0.0)
        self.assertFalse(profile["has_encounter_records"])

        # Another character with the same class also starts with independent combat history.
        self.db.switch_active_character_snapshot("Ayla")
        self.db.update_character_vitals(char_name="Ayla", class_name="Warrior", level=30)
        self.assertEqual(self.db.get_mob_encounters("a red dragon"), [])
        self.assertEqual(self.db.get_boss_fights("a red dragon"), [])
        self.assertIsNone(self.db.get_latest_loss_for_mob("a red dragon"))

        # Legacy rows without provenance are preserved but never assigned to the active character.
        self.db.conn.execute(
            "INSERT INTO boss_fights (ts, clock_ts, mob_name, outcome) VALUES (?, ?, ?, ?)",
            ("2026-12-30T00:00:00+00:00", 1_750_000_000.0, "a red dragon", "death"),
        )
        self.db.conn.commit()
        self.assertEqual(self.db.get_boss_fights("a red dragon"), [])

    def test_unassigned_combat_history_is_not_returned_as_personal_history(self) -> None:
        # Imported/legacy rows with NULL provenance remain available to explicit
        # world-history inspection, but never become a personal readiness profile.
        self.db.conn.execute(
            """INSERT INTO mob_encounters
               (ts, utc_epoch, mob_name, norm_mob_name, outcome, char_key, class_key)
               VALUES (?, ?, ?, ?, ?, NULL, NULL)""",
            ("2026-12-30T00:00:00+00:00", 1_750_000_000.0,
             "a red dragon", "red dragon", "death"),
        )
        self.db.conn.execute(
            """INSERT INTO boss_fights
               (ts, clock_ts, mob_name, outcome, char_key, class_key)
               VALUES (?, ?, ?, ?, NULL, NULL)""",
            ("2026-12-30T00:00:00+00:00", 1_750_000_000.0,
             "a red dragon", "death"),
        )
        self.db.conn.execute(
            """INSERT INTO combat_logs
               (ts, mob_name, actions_json, result, char_key, class_key)
               VALUES (?, ?, ?, ?, ?, ?)""",
            ("2026-12-30T00:00:00+00:00", "a red dragon", "[]", "death",
             "__unassigned__", "__unassigned__"),
        )
        self.db.conn.commit()

        self.db.update_character_vitals(char_name="", class_name="")
        self.assertEqual(self.db.get_mob_encounters("a red dragon"), [])
        self.assertEqual(self.db.get_boss_fights("a red dragon"), [])
        self.assertIsNone(self.db.get_latest_loss_for_mob("a red dragon"))
        self.assertEqual(self.db.get_combat_logs(mob_name="a red dragon"), [])
        self.assertFalse(
            self.db.get_mob_combat_profile("a red dragon", player_level=1, gear_score=0.0)
            ["has_encounter_records"]
        )
        self.assertEqual(
            len(self.db.get_mob_encounters("a red dragon", include_other_characters=True)), 1
        )
        self.assertEqual(
            len(self.db.get_boss_fights("a red dragon", include_other_characters=True)), 1
        )




    def test_dynamic_flee_threshold_rises_with_burst_and_heal_before_flee(self) -> None:
        self.assertEqual(BossEngine.compute_dynamic_flee_hp_pct(10, 200), 0.35)
        self.assertEqual(BossEngine.compute_dynamic_flee_hp_pct(55, 200), 0.55)
        self.assertEqual(BossEngine.compute_dynamic_flee_hp_pct(90, 200), 0.80)

        r1 = self.db.upsert_room(10, "Arena", "Valen", visited=True)
        self.db.upsert_room_exit(from_room_key=r1, direction="south", to_room_key="11::Exit::Valen", verified=True)
        self.db.upsert_skill("Cleric", "Spell", 5, "cure serious", 95)
        self.db.upsert_character_skill(
            char_name="Ayla", class_name="Cleric", skill_type="Spell",
            skill_name="cure serious", unlocked_level=5, current_pct=95, adept_pct=95, category="survival",
        )
        self.db.update_character_vitals(
            char_name="Ayla",
            class_name="Cleric",
            level=20,
            hp_cur=95,
            hp_max=200,
            resource_type="m",
            resource_cur=80,
            resource_max=100,
            room_vnum=10,
            room_area="Valen",
            room_key=r1,
        )

        sent: list[str] = []

        async def transport(cmd: str) -> list[str]:
            sent.append(cmd)
            if "cure serious" in cmd:
                self.db.update_character_vitals(hp_cur=145, resource_cur=65)
                return ["You feel better!", "<145/200hp 65/100m 100mv 0/1000 0 >[excellent]"]
            if cmd == "flee":
                return ["You flee from combat!"]
            return []

        gate = CommandGate(self.db, transport, clock=self.clock)
        surv = SurvivalPlanner(self.db, gate, clock=self.clock)
        skills = SkillsManager(self.db, gate, surv)
        bosses = BossEngine(self.db, gate, surv, skills=skills, clock=self.clock)
        combat = CombatEngine(self.db, gate, surv, bosses=bosses, clock=self.clock)

        combat._ensure_fight("Shadow Beast", "beast")
        combat.active_fight.max_burst = 60  # flee_hp = 2*60/200 = 0.60 (120 hp)
        combat.active_fight.rounds = 3

        # Case 1: hp=95 < 120 (0.60 * 200), hp(95) > burst(60), heal spell available -> heals FIRST!
        res1 = asyncio.run(
            combat.run_combat_step("beast", [CombatActionSpec("kill {target}", "kill")])
        )
        self.assertEqual(res1["outcome"], "healed")
        self.assertIn("cast 'cure serious'", sent[-1])

        # Case 2: hp drops to 50 <= burst(60) -> cannot risk round to heal -> must FLEE!
        self.db.update_character_vitals(hp_cur=50, in_combat=1)
        self.db.upsert_help_topic("WIMPY", 0, ["WIMPY"], "WIMPY", body_plain="wimpy sets flee hp")
        self.db.upsert_help_topic("FLEE", 0, ["FLEE"], "FLEE", body_plain="flee exits combat")
        res2 = asyncio.run(
            combat.run_combat_step("beast", [CombatActionSpec("kill {target}", "kill")])
        )
        self.assertEqual(res2["outcome"], "fled")
        self.assertEqual(sent[-1], "flee")

    def test_unknown_strong_mob_scouted_first_and_early_round_burst_flee(self) -> None:
        r1 = self.db.upsert_room(20, "Dark Cavern", "Underworld", visited=True)
        self.db.update_character_vitals(
            char_name="Dorn",
            class_name="Warrior",
            level=15,
            hp_cur=150,
            hp_max=150,
            resource_type="m",
            resource_cur=50,
            resource_max=50,
            room_vnum=20,
            room_area="Underworld",
            room_key=r1,
        )

        sent: list[str] = []

        async def transport(cmd: str) -> list[str]:
            sent.append(cmd)
            if cmd.startswith("consider"):
                return ["The Dread Lich would kill you easily!"]
            return ["Your slash hits The Dread Lich."]

        gate = CommandGate(self.db, transport, clock=self.clock)
        surv = SurvivalPlanner(self.db, gate, clock=self.clock)
        bosses = BossEngine(self.db, gate, surv, clock=self.clock)
        combat = CombatEngine(self.db, gate, surv, bosses=bosses, clock=self.clock)

        # Must send consider FIRST and abort without ever sending 'kill lich'
        step_res = asyncio.run(
            combat.run_combat_step("lich", [CombatActionSpec("kill {target}", "kill")])
        )
        self.assertEqual(step_res["outcome"], "blocked_by_boss_readiness")
        self.assertEqual(sent, ["consider lich"])

        # Also test rounds 1-2 burst exceeding HP budget triggers immediate flee
        combat._ensure_fight("Ambush Demon", "demon")
        combat.active_fight.rounds = 1
        combat.active_fight.round_damages = [90]
        self.db.update_character_vitals(hp_cur=60, hp_max=150)
        flee_now, reason = combat.should_flee()
        self.assertTrue(flee_now)
        self.assertIn("scout_burst_exceeded_budget", str(reason))

    def test_failed_readiness_picks_gear_goal_and_danger_room_avoidance(self) -> None:
        r_safe = self.db.upsert_room(1, "Town Gate", "Midgard", visited=True)
        r_boss = self.db.upsert_room(2, "Throne of Ash", "Dark Keep", visited=True)
        r_alt = self.db.upsert_room(3, "Side Hall", "Midgard", visited=True)
        self.db.upsert_room_exit(from_room_key=r_safe, direction="north", to_room_key=r_boss, to_vnum=2, verified=True)
        self.db.upsert_room_exit(from_room_key=r_boss, direction="south", to_room_key=r_safe, to_vnum=1, verified=True)
        self.db.upsert_room_exit(from_room_key=r_safe, direction="east", to_room_key=r_alt, to_vnum=3, verified=True)

        self.db.update_character_vitals(
            char_name="Dorn",
            class_name="Warrior",
            level=25,
            hp_cur=140,
            hp_max=200,
            resource_type="m",
            resource_cur=50,
            resource_max=100,
            room_vnum=1,
            room_area="Midgard",
            room_key=r_safe,
        )
        self.db.set_kv("recall_room_key", r_safe)
        self.db.upsert_mob(
            name="Lord Malakor",
            consider_text="Lord Malakor is much tougher than you.",
            mob_level=40,
        )
        self.db.set_kv("active_hunt_target", "Lord Malakor")

        async def noop(_cmd: str) -> list[str]:
            return []

        gate = CommandGate(self.db, noop, clock=self.clock)
        surv = SurvivalPlanner(self.db, gate, clock=self.clock)
        skills = SkillsManager(self.db, gate, surv)
        equip = EquipmentManager(self.db, gate, surv)
        bosses = BossEngine(self.db, gate, surv, skills=skills, clock=self.clock)
        combat = CombatEngine(self.db, gate, surv, bosses=bosses, clock=self.clock)
        planner = TaskPlanner(self.db, surv, combat, skills, equip, bosses=bosses)

        # Unready (HP 140 < 3*burst, no heal, etc.) -> chooses gear goal instead of attacking boss
        task = planner.plan_next_task(self.db.get_character_state())
        self.assertEqual(task.task_type, "equipment")
        self.assertEqual(task.metadata.get("action"), "gear_goal")
        self.assertIsNotNone(self.db.get_kv("boss_readiness_blocked"))

        # Record a death to Lord Malakor in r_boss -> r_boss marked dangerous & avoided
        bosses.record_fight_outcome(
            mob_name="Lord Malakor",
            outcome="death",
            room_key=r_boss,
            room_vnum=2,
            area="Dark Keep",
            round_damages=[90, 110],
            rounds=2,
        )
        boss_room = self.db.get_room(r_boss)
        self.assertEqual(boss_room["dangerous"], 1)

        mapper = WorldMapper(self.db, gate, mirror_to_mudlet=False, bosses=bosses, clock=self.clock)
        p_blocked = find_shortest_path(
            self.db,
            r_safe,
            r_boss,
            avoid_dangerous=True,
            room_safety_fn=mapper._is_room_enterable,
        )
        self.assertIsNone(p_blocked)

    def test_no_retry_within_15m_of_loss_and_retry_after_improvement(self) -> None:
        r1 = self.db.upsert_room(30, "Crypt", "Tomb", visited=True)
        self.db.upsert_room_exit(from_room_key=r1, direction="up", to_room_key="31::Stairs::Tomb", verified=True)
        self.db.upsert_skill("Cleric", "Spell", 1, "heal", 95)
        self.db.update_character_vitals(
            char_name="Vex",
            class_name="Cleric",
            level=20,
            hp_cur=250,
            hp_max=250,
            resource_type="m",
            resource_cur=100,
            resource_max=100,
            room_vnum=30,
            room_area="Tomb",
            room_key=r1,
        )

        async def noop(_cmd: str) -> list[str]:
            return []

        gate = CommandGate(self.db, noop, clock=self.clock)
        surv = SurvivalPlanner(self.db, gate, clock=self.clock)
        bosses = BossEngine(self.db, gate, surv, clock=self.clock)

        bosses.record_fight_outcome(
            mob_name="Bone King",
            outcome="death",
            room_key=r1,
            round_damages=[50, 70],
            rounds=2,
        )

        # 5 minutes later (even with level up!) -> still blocked by strict 15-minute lockout
        self.clock.advance(300.0)
        self.db.update_character_vitals(level=22, hp_max=320, hp_cur=320)
        ok_early, reason_early = bosses.can_retry_boss("Bone King")
        self.assertFalse(ok_early)
        self.assertIn("15m_lockout", reason_early)

        # Reset stats to loss baseline and advance past 15 minutes -> still blocked without improvement
        self.db.update_character_vitals(level=20, hp_max=250, hp_cur=250)
        self.clock.advance(700.0)  # total 1000s > 900s
        ok_no_imp, _ = bosses.can_retry_boss("Bone King")
        self.assertFalse(ok_no_imp)

        # Improve level/HP/gear after 15m -> retry allowed!
        self.db.update_character_vitals(level=21, hp_max=280, hp_cur=280)
        ok_imp, reason_imp = bosses.can_retry_boss("Bone King")
        self.assertTrue(ok_imp)
        self.assertEqual(reason_imp, "readiness_improved_after_lockout")

    def test_consumables_used_only_when_identified_and_count_tracked(self) -> None:
        self.db.upsert_skill("Mage", "Spell", 1, "identify", 95)
        self.db.upsert_character_skill(
            char_name="Lyra", class_name="Mage", skill_type="Spell",
            skill_name="identify", unlocked_level=1, current_pct=95, adept_pct=95, category="utility",
        )
        self.db.update_character_vitals(
            char_name="Lyra",
            class_name="Mage",
            level=15,
            hp_cur=100,
            hp_max=100,
            resource_type="m",
            resource_cur=100,
            resource_max=100,
        )

        # Unidentified potion stored in DB must NOT be used
        self.db.upsert_consumable(
            item_key="mystery_vial",
            item_name="a swirling green vial",
            keyword="vial",
            item_type="potion",
            role="healing",
            count=2,
            identified=False,
        )

        sent: list[str] = []

        async def transport(cmd: str) -> list[str]:
            sent.append(cmd)
            if cmd == "cast 'identify' elixir":
                return [
                    "Object 'a crimson healing elixir' is a potion.",
                    "Special properties: magic",
                    "Its weight is 1, value is 250, and level is 10.",
                    "Spell 1: cure critical",
                ]
            if cmd == "cast 'identify' scroll":
                return [
                    "Object 'a scroll of sanctuary' is a scroll.",
                    "Its weight is 1, value is 400, and level is 15.",
                    "Spell 1: sanctuary",
                ]
            return ["You feel much better!"]

        gate = CommandGate(self.db, transport, clock=self.clock)
        surv = SurvivalPlanner(self.db, gate, clock=self.clock)
        cat = CatalogueManager(self.db, gate, surv, clock=self.clock)
        bosses = BossEngine(self.db, gate, surv, clock=self.clock)

        # Unidentified vial must NOT be used
        r_unid = asyncio.run(bosses.use_consumable("healing", preferred_keyword="vial"))
        self.assertFalse(r_unid["used"])
        self.assertEqual(sent, [])

        # Identify healing potion twice (2 in stock) + buff scroll via CatalogueManager
        asyncio.run(cat.identify_or_inspect_item("elixir", item_name_hint="a crimson healing elixir"))
        asyncio.run(cat.identify_or_inspect_item("elixir", item_name_hint="a crimson healing elixir"))
        asyncio.run(cat.identify_or_inspect_item("scroll", item_name_hint="a scroll of sanctuary"))

        # First quaff -> count 2 -> 1
        r1 = asyncio.run(bosses.use_consumable("healing", preferred_keyword="elixir"))
        self.assertTrue(r1["used"])
        self.assertEqual(r1["command"], "quaff elixir")
        self.assertEqual(r1["remaining_count"], 1)

        # Advance clock past cooldown & quaff again -> count 1 -> 0
        self.clock.advance(5.0)
        r2 = asyncio.run(bosses.use_consumable("healing", preferred_keyword="elixir"))
        self.assertTrue(r2["used"])
        self.assertEqual(r2["remaining_count"], 0)

        # Now empty -> refused
        r3 = asyncio.run(bosses.use_consumable("healing", preferred_keyword="elixir"))
        self.assertFalse(r3["used"])

        # Buff scroll works too -> recite scroll & sets active_buffs
        rb = asyncio.run(bosses.use_consumable("buff"))
        self.assertTrue(rb["used"])
        self.assertEqual(rb["command"], "recite scroll")
        self.assertIn("sanctuary", self.db.get_kv("active_buffs", []))

    def test_boss_retry_lockout_survives_process_restart_and_legacy_records(self) -> None:
        import time as _time
        from datetime import datetime, timezone

        wall = FakeClock(1_750_000_000.0)
        mono1 = FakeClock(80_000.0)
        r1 = self.db.upsert_room(31, "Ash Vault", "Tomb", visited=True)
        self.db.update_character_vitals(
            char_name="Vex",
            class_name="Cleric",
            level=20,
            hp_cur=250,
            hp_max=250,
            room_vnum=31,
            room_area="Tomb",
            room_key=r1,
        )

        async def noop(_cmd: str) -> list[str]:
            return []

        gate1 = CommandGate(self.db, noop, clock=mono1)
        surv1 = SurvivalPlanner(self.db, gate1, clock=mono1, wall_clock=wall)
        bosses1 = BossEngine(self.db, gate1, surv1, clock=mono1, wall_clock=wall)
        bosses1.record_fight_outcome(
            mob_name="Ash Wyrm",
            outcome="death",
            room_key=r1,
            round_damages=[80, 90],
            rounds=2,
        )
        saved_loss = self.db.get_latest_loss_for_mob("Ash Wyrm")
        self.assertIsNotNone(saved_loss)
        self.assertAlmostEqual(float(saved_loss["clock_ts"]), 1_750_000_000.0, places=2)

        # Simulated process restart: monotonic clock resets from 80,000 -> 5.0
        mono2 = FakeClock(5.0)
        wall.advance(300.0)  # +5 minutes real time
        gate2 = CommandGate(self.db, noop, clock=mono2)
        surv2 = SurvivalPlanner(self.db, gate2, clock=mono2, wall_clock=wall)
        bosses2 = BossEngine(self.db, gate2, surv2, clock=mono2, wall_clock=wall)
        ok_5m, reason_5m = bosses2.can_retry_boss("Ash Wyrm")
        self.assertFalse(ok_5m)
        self.assertIn("post_loss_15m_lockout", reason_5m)

        # Past 15m without improvement -> still awaits 4h cooldown; after 4h -> allowed
        wall.advance(700.0)  # +1000s total
        ok_16m, _ = bosses2.can_retry_boss("Ash Wyrm")
        self.assertFalse(ok_16m)
        wall.advance(4.0 * 3600.0)
        ok_4h, reason_4h = bosses2.can_retry_boss("Ash Wyrm")
        self.assertTrue(ok_4h)
        self.assertIn("cooldown_", reason_4h)

        # Legacy monotonic clock_ts with valid ISO ts -> preserves remaining lockout without reading monotonic clock_ts
        recent_iso = datetime.fromtimestamp(wall() - 300.0, tz=timezone.utc).isoformat()
        self.db.conn.execute(
            """
            INSERT INTO boss_fights (ts, clock_ts, mob_name, outcome, player_level, player_max_hp, gear_score, char_key, class_key)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (recent_iso, 50_000.0, "Legacy Wyrm", "death", 20, 250, 0.0, "vex", "cleric"),
        )
        self.db.conn.commit()
        ok_leg, reason_leg = bosses2.can_retry_boss("Legacy Wyrm")
        self.assertFalse(ok_leg)
        self.assertIn("post_loss_15m_lockout", reason_leg)

        # Legacy monotonic clock_ts with ambiguous/corrupt ts -> never extends lockout indefinitely
        self.db.conn.execute(
            """
            INSERT INTO boss_fights (ts, clock_ts, mob_name, outcome, player_level, player_max_hp, gear_score, char_key, class_key)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            ("not-a-timestamp", 50_000.0, "Ambiguous Wyrm", "death", 20, 250, 0.0, "vex", "cleric"),
        )
        self.db.conn.commit()
        ok_amb, _ = bosses2.can_retry_boss("Ambiguous Wyrm")
        self.assertTrue(ok_amb)

        # Production default clock=time.monotonic uses UTC epoch >= 1e9 for persisted writes
        surv_prod = SurvivalPlanner(self.db, gate2, clock=_time.monotonic)
        bosses_prod = BossEngine(self.db, gate2, surv_prod, clock=_time.monotonic)
        bosses_prod.record_fight_outcome(
            mob_name="Prod Wyrm",
            outcome="death",
            room_key=r1,
            round_damages=[90],
            rounds=1,
        )
        prod_row = self.db.get_latest_loss_for_mob("Prod Wyrm")
        self.assertGreaterEqual(float(prod_row["clock_ts"]), 1_000_000_000.0)


if __name__ == "__main__":
    unittest.main()
