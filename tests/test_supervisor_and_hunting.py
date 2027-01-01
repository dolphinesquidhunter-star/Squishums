import asyncio
import json
import random
import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path

from dod_bot_pkg.bosses import BossEngine
from dod_bot_pkg.brain import BotBrain
from dod_bot_pkg.catalogue import CatalogueManager
from dod_bot_pkg.combat import CombatEngine
from dod_bot_pkg.command_gate import CommandGate
from dod_bot_pkg.config import BotConfig
from dod_bot_pkg.db import BotDatabase
from dod_bot_pkg.equipment import EquipmentManager
from dod_bot_pkg.hunting import HuntingManager
from dod_bot_pkg.ladder import AreaLadderManager, KnatSurveyManager
from dod_bot_pkg.mapper import WorldMapper
from dod_bot_pkg.orchestrator import BotOrchestrator
from dod_bot_pkg.planner import PlannedTask, TaskPlanner
from dod_bot_pkg.skills import SkillsManager
from dod_bot_pkg.supervisor import ActivePlaySupervisor, LessonFixEngine
from dod_bot_pkg.survival import SurvivalPlanner


class FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = float(start)

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> float:
        self.now += float(seconds)
        return self.now


class TestSupervisorAndHunting(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.clock = FakeClock(1000.0)
        self.db_path = str(self.tmp_dir / "test.db")
        self.db = BotDatabase(self.db_path)

    def tearDown(self) -> None:
        self.db.close()
        self._tmp.cleanup()

    def test_cartobot_repeat_kill_xp_taper_matches_smaug_formula(self) -> None:
        from dod_bot_pkg.hunting import HuntingManager

        expected = {
            0: 1.0,
            9: 0.55,
            10: 0.5,
            11: 0.225,
            15: 0.125,
            16: 0.066667,
            19: 0.016667,
            20: 0.0,
            25: 0.0,
        }
        for kills, multiplier in expected.items():
            with self.subTest(kills=kills):
                self.assertAlmostEqual(
                    HuntingManager.compute_killtrack_xp_multiplier(kills),
                    multiplier,
                    places=5,
                )

    def test_zero_xp_marks_only_first_zero_payout_not_repeat_kill_taper(self) -> None:
        from dod_bot_pkg.hunting import HuntingManager

        gate = CommandGate(self.db, lambda _cmd: [], clock=self.clock)
        hunting = HuntingManager(self.db, gate, wall_clock=self.clock)

        hunting.record_kill_in_ring("a rat", level=10, xp_gained=0)
        self.assertTrue(hunting.is_mob_zero_xp("rat", 10))
        self.assertTrue(hunting.is_mob_zero_xp("rat", 11))
        self.assertFalse(hunting.is_mob_zero_xp("rat", 9))
        # Like Cartobot, a later positive payout clears the stale no-XP mark.
        hunting.record_kill_in_ring("rat", level=10, xp_gained=1200)
        self.assertFalse(hunting.is_mob_zero_xp("rat", 10))

        hunting.record_kill_in_ring("wolf", level=10, xp_gained=100)
        hunting.record_kill_in_ring("wolf", level=10, xp_gained=0)
        self.assertFalse(hunting.is_mob_zero_xp("wolf", 10))

        hunting.record_kill_in_ring("boar", level=10, xp_gained=None)
        hunting.record_kill_in_ring("boar", level=10, xp_gained=0)
        self.assertTrue(hunting.is_mob_zero_xp("boar", 10))

    def test_zero_xp_marks_are_scoped_to_character_snapshot(self) -> None:
        from dod_bot_pkg.hunting import HuntingManager

        self.db.update_character_vitals(char_name="FirstChar", class_name="Warrior", level=10)
        gate = CommandGate(self.db, lambda _cmd: [], clock=self.clock)
        hunting = HuntingManager(self.db, gate, wall_clock=self.clock)
        hunting.record_mob_zero_xp("rat", 10)

        self.db.switch_active_character_snapshot("SecondChar")
        self.assertFalse(hunting.is_mob_zero_xp("rat", 10))

        self.db.switch_active_character_snapshot("FirstChar")
        self.assertTrue(hunting.is_mob_zero_xp("rat", 10))

    def test_cartobot_rotation_waits_until_recent_earners_are_worn(self) -> None:
        from dod_bot_pkg.hunting import HuntingManager

        ring = [{"mob": "desert troll", "count": 8, "xp": 12000, "best_xp": 12000, "ts": self.clock()}]
        self.db.set_kv("killtrack_fifo_ring", ring)
        gate = CommandGate(self.db, lambda _cmd: [], clock=self.clock)
        hunting = HuntingManager(self.db, gate, wall_clock=self.clock)
        self.assertFalse(hunting._cartobot_rotation_needed())

        ring[0]["count"] = 9
        self.db.set_kv("killtrack_fifo_ring", ring)
        self.assertTrue(hunting._cartobot_rotation_needed())

        ring[0]["count"] = 9
        ring[0]["best_paid_ts"] = self.clock() - 86401
        ring[0]["ts"] = self.clock()  # repeat zero-XP kills must not renew the earner window
        self.db.set_kv("killtrack_fifo_ring", ring)
        self.assertFalse(hunting._cartobot_rotation_needed())

    def test_cartobot_zero_xp_filler_requires_off_ring_and_five_safe_wins(self) -> None:
        from dod_bot_pkg.hunting import HuntingManager

        room_key = self.db.upsert_room(1999, "Test Room", "Test Area", visited=True)
        self.db.update_character_vitals(
            char_name="Test",
            class_name="Warrior",
            level=10,
            hp_cur=100,
            hp_max=100,
            room_key=room_key,
            room_vnum=1999,
            room_area="Test Area",
        )
        self.db.upsert_mob(
            name="rat",
            consider_text="The rat looks like an even match for you.",
            mob_level=10,
        )
        self.db.set_kv(
            "killtrack_fifo_ring",
            [{"mob": "desert troll", "count": 11, "xp": 12000, "best_xp": 12000, "ts": self.clock()}],
        )
        gate = CommandGate(self.db, lambda _cmd: [], clock=self.clock)
        surv = SurvivalPlanner(self.db, gate, clock=self.clock)
        bosses = BossEngine(self.db, gate, surv, clock=self.clock)
        hunting = HuntingManager(self.db, gate, bosses=bosses, wall_clock=self.clock)
        state = self.db.get_character_state()
        hunting.record_mob_zero_xp("rat", 10)
        safe_profile = {
            "comparable": {
                "victories": 5,
                "flees": 0,
                "deaths": 0,
            }
        }
        with patch.object(self.db, "get_mob_combat_profile", return_value=safe_profile):
            self.assertTrue(hunting._is_cartobot_rotation_filler("rat", state))

            # A mob still in the FIFO cannot rotate the worn earner off it.
            self.db.set_kv(
                "killtrack_fifo_ring",
                [
                    {"mob": "desert troll", "count": 11, "xp": 12000, "best_xp": 12000, "ts": self.clock()},
                    {"mob": "rat", "count": 1, "xp": 0, "best_xp": 0, "ts": self.clock()},
                ],
            )
            self.assertFalse(hunting._is_cartobot_rotation_filler("rat", state))

    def test_nonaggressive_strong_bystander_blocks_unless_proven_safe(self) -> None:
        from dod_bot_pkg.hunting import HuntingManager

        room_key = self.db.upsert_room(1998, "Hunting Room", "Test Area", visited=True)
        self.db.update_character_vitals(
            char_name="Test",
            class_name="Warrior",
            level=10,
            hp_cur=100,
            hp_max=100,
            room_key=room_key,
            room_vnum=1998,
            room_area="Test Area",
        )
        self.db.upsert_mob(name="hulking troll", mob_level=13, aggro=False)
        gate = CommandGate(self.db, lambda _cmd: [], clock=self.clock)
        hunting = HuntingManager(self.db, gate, wall_clock=self.clock)
        state = self.db.get_character_state()
        mobs = ["A hulking troll is standing here."]
        reason = hunting._has_dangerous_room_bystander(mobs, state, room_key=room_key)
        self.assertTrue(reason and reason.startswith("strong_high_level_bystander:"))
        self.assertIn("hulking troll", reason.lower())

        proven_safe = {
            "comparable": {"victories": 5, "flees": 1, "deaths": 0}
        }
        with patch.object(self.db, "get_mob_combat_profile", return_value=proven_safe):
            self.assertIsNone(
                hunting._has_dangerous_room_bystander(mobs, state, room_key=room_key)
            )

    def test_hunting_pick_target_exclusions_xp_ranking_and_keep_wings(self) -> None:
        r_start = self.db.upsert_room(1600, "Keep Entry Hall", "Hobgoblin Keep", visited=True)
        r_west = self.db.upsert_room(
            1608,
            "Northern Outer Courtyard - West Wing",
            "Hobgoblin Keep",
            description="Orc thieves skulk along the western wall.",
            visited=True,
        )
        r_yigos = self.db.upsert_room(1710, "Yigos's Throne Room", "Hobgoblin Keep", visited=True)
        r_east = self.db.upsert_room(
            1711,
            "Ankheg Burrow (Eastern Wing)",
            "Hobgoblin Keep",
            description="An Ankheg tunnels through the east wing.",
            visited=True,
        )
        self.db.upsert_room_exit(from_room_key=r_start, direction="west", to_room_key=r_west, to_vnum=1608, verified=True)
        self.db.upsert_room_exit(from_room_key=r_west, direction="east", to_room_key=r_start, to_vnum=1600, verified=True)
        self.db.upsert_room_exit(from_room_key=r_start, direction="north", to_room_key=r_yigos, to_vnum=1710, verified=True)
        self.db.upsert_room_exit(from_room_key=r_yigos, direction="south", to_room_key=r_start, to_vnum=1600, verified=True)
        self.db.upsert_room_exit(from_room_key=r_yigos, direction="east", to_room_key=r_east, to_vnum=1711, verified=True)

        self.db.update_character_vitals(
            char_name="Kael",
            class_name="Warrior",
            level=6,
            hp_cur=120,
            hp_max=120,
            resource_type="mana",
            resource_cur=100,
            resource_max=100,
            mv_cur=120,
            mv_max=120,
            room_key=r_start,
            room_vnum=1600,
            room_area="Hobgoblin Keep",
        )

        # Register exclusions and room mobs
        # Keep this target room below Cartobot's five-mob crowd cutoff.
        # The other exclusion classes are checked independently below.
        mobs_in_entry = ["A hobgoblin sentry is standing here."]
        self.db.conn.execute(
            "UPDATE rooms SET mobs_seen_json = ? WHERE room_key = ?",
            (json.dumps(mobs_in_entry), r_start),
        )
        self.db.conn.execute(
            "UPDATE rooms SET mobs_seen_json = ? WHERE room_key = ?",
            (json.dumps(["An orc thief is sneaking around here."]), r_west),
        )
        self.db.conn.execute(
            "UPDATE rooms SET mobs_seen_json = ? WHERE room_key = ?",
            (json.dumps(["A giant Ankheg is standing here."]), r_east),
        )
        self.db.conn.execute(
            "UPDATE rooms SET mobs_seen_json = ? WHERE room_key = ?",
            (json.dumps(["Yigos sits here."]), r_yigos),
        )
        self.db.upsert_mob(name="ancient dragon", consider_text="The ancient dragon is far stronger than you!", mob_level=45)
        self.db.upsert_mob(name="Gorstal", mob_level=12)
        self.db.record_kill("goblin scout", r_start, 1600, "Hobgoblin Keep", xp_gained=100, time_to_kill_sec=12.0)
        self.db.record_kill("hobgoblin sentry", r_start, 1600, "Hobgoblin Keep", xp_gained=360, time_to_kill_sec=10.0)
        self.db.conn.commit()

        sent: list[str] = []

        async def fake_transport(cmd: str) -> list[str]:
            sent.append(cmd)
            if cmd.startswith("consider "):
                return ["The hobgoblin sentry looks like an even match for you."]
            return []

        gate = CommandGate(self.db, fake_transport, clock=self.clock)
        surv = SurvivalPlanner(self.db, gate, clock=self.clock)
        skills = SkillsManager(self.db, gate, surv)
        bosses = BossEngine(self.db, gate, surv, skills=skills, clock=self.clock, ankheg_min_level=25)
        combat = CombatEngine(self.db, gate, surv, bosses=bosses, clock=self.clock)
        ladder = AreaLadderManager(self.db, gate, clock=self.clock)
        knat = KnatSurveyManager(
            self.db,
            gate,
            catalogue=CatalogueManager(self.db, gate, surv),
            equipment=EquipmentManager(self.db, gate, surv),
            survival=surv,
            ladder=ladder,
        )
        lessons = LessonFixEngine(self.db, gate, clock=self.clock, fixes_report_path=str(self.tmp_dir / "fixes.txt"))
        hunting = HuntingManager(self.db, gate, bosses=bosses, combat=combat, skills=skills, ladder=ladder, knat_survey=knat, lessons=lessons)

        st = self.db.get_character_state()
        pick = asyncio.run(hunting.pick_target(st))
        self.assertTrue(pick["found"])
        self.assertIn("hobgoblin sentry", pick["mob_name"].lower())
        self.assertIn("hobgoblin sentry", str(self.db.get_kv("active_hunt_target") or "").lower())
        self.assertIn("consider sentry", sent)

        self.assertIn("shopkeeper", hunting.is_excluded_mob("Bob the shopkeeper", st)[1])
        self.assertEqual(hunting.is_excluded_mob("A Knat guard", st)[1], "guard_hunting_disabled")
        self.assertEqual(hunting.is_excluded_mob("The quest clerk", st)[1], "quest_giver")
        self.assertEqual(hunting.is_excluded_mob("A swarm of lemmings", st)[1], "roaming_aggro")
        self.assertIn("far_stronger", hunting.is_excluded_mob("An ancient dragon", st)[1])

        # Cartobot's >=5-mob room guard must block hunting regardless of an easy target.
        crowd = [
            "A rat is standing here.",
            "A goblin is standing here.",
            "A wolf is standing here.",
            "A snake is standing here.",
            "A beetle is standing here.",
        ]
        self.db.conn.execute(
            "UPDATE rooms SET mobs_seen_json = ? WHERE room_key = ?",
            (json.dumps(crowd), r_start),
        )
        self.db.conn.commit()
        pick_crowd = asyncio.run(hunting.pick_target(st))
        self.assertFalse(pick_crowd["found"])
        self.assertEqual(pick_crowd["reason"], "overcrowded_room:5_mobs")

        # Empty room routes to Hobgoblin Keep western wing and avoids Ankheg / eastern wing
        self.db.conn.execute("UPDATE rooms SET mobs_seen_json = '[]' WHERE room_key = ?", (r_start,))
        self.db.conn.commit()
        pick_empty = asyncio.run(hunting.pick_target(st))
        self.assertFalse(pick_empty["found"])
        dest = pick_empty["destination"]
        self.assertIsNotNone(dest)
        self.assertEqual(dest["room_key"], r_west)
        self.assertTrue(dest["western_wing"])

    def test_fresh_char_bootstrap_gurg_followup_and_general_npc_recorded_only(self) -> None:
        r_smithy = self.db.upsert_room(
            1732,
            "Hilorex's Smithy",
            "Academy of Hilorex",
            description="A huge Cyclopean blacksmith is here forging weapons and armor.",
            visited=True,
        )
        self.db.update_character_vitals(
            char_name="Novice",
            class_name="Warrior",
            level=1,
            hp_cur=26,
            hp_max=26,
            resource_type="mana",
            resource_cur=120,
            resource_max=120,
            mv_cur=110,
            mv_max=110,
            room_key=r_smithy,
            room_vnum=1732,
            room_area="Academy of Hilorex",
        )
        # Skip prior steps straight to starter_smithy so test focuses cleanly on Gurg follow-up + NPC rules
        for step in ("starter_guide", "route_to_chest", "starter_chest", "move_to_smithy"):
            self.db.upsert_bootstrap_step(step, "done")

        inv_weapon = [False]
        wielded = [False]
        sent: list[str] = []

        async def fake_transport(cmd: str) -> list[str]:
            sent.append(cmd)
            if cmd == "inventory":
                lines = ["You are carrying:"]
                if inv_weapon[0]:
                    lines.append("  a steel longsword")
                return lines
            if cmd == "say I need a weapon":
                return ['Gurg tells you, "For starters, say \'forged blade please\'."']
            if cmd == "say forged blade please":
                inv_weapon[0] = True
                return ["Gurg hands you a steel longsword."]
            if cmd.startswith("wield "):
                wielded[0] = True
                return ["You wield a steel longsword."]
            if cmd == "equipment":
                return ["You are using:", "<wielded>           a steel longsword"] if wielded[0] else ["You are using:"]
            if cmd.startswith("examine "):
                return ["a steel longsword is a sturdy slash weapon."]
            if cmd == "help slash":
                return ["Slash skill lets you wield swords and axes."]
            return []

        gate = CommandGate(self.db, fake_transport, clock=self.clock)
        surv = SurvivalPlanner(self.db, gate, clock=self.clock)
        skills = SkillsManager(self.db, gate, surv)
        cat = CatalogueManager(self.db, gate, surv, clock=self.clock)
        eq = EquipmentManager(self.db, gate, surv, catalogue=cat, clock=self.clock)
        mapper = WorldMapper(self.db, gate, clock=self.clock)
        boot = BootstrapManager_for_test(self.db, gate, mapper, eq, skills, surv, self.clock, self.tmp_dir)

        self.assertTrue(boot.is_fresh_character(self.db.get_character_state()))
        res = asyncio.run(boot.run_next_step())
        self.assertEqual(res["step"], "starter_smithy")
        self.assertEqual(res["status"], "done")
        self.assertIn("say forged blade please", sent)
        self.assertEqual(sent.count("say forged blade please"), 1)

        instr = self.db.get_npc_instructions(context="starter_flow")
        self.assertTrue(any(r["phrase"] == "forged blade please" and r["outcome"] == "weapon_granted" for r in instr))
        sw = self.db.get_starter_weapons("Warrior")
        self.assertEqual(len(sw), 1)
        self.assertEqual(sw[0]["weapon_name"], "a steel longsword")

        # Outside starter flow: BotBrain records NPC instruction as recorded_only and NEVER speaks it
        cfg = BotConfig(
            db_path=str(self.tmp_dir / "brain_npc.db"),
            supervisor_report_path=str(self.tmp_dir / "sup.txt"),
            fixes_report_path=str(self.tmp_dir / "fix.txt"),
        )
        brain = BotBrain(config=cfg, clock=self.clock)
        try:
            brain.kill_switch_active = False
            brain.on_incoming_line(
                'A wandering sage tells you, "Ask the guard, say \'open the gate\'."',
                'A wandering sage tells you, "Ask the guard, say \'open the gate\'."',
            )
            gen_rows = brain.db.get_npc_instructions(context="general")
            self.assertEqual(len(gen_rows), 1)
            self.assertEqual(gen_rows[0]["phrase"], "open the gate")
            self.assertEqual(gen_rows[0]["outcome"], "recorded_only")
            self.assertEqual(gen_rows[0]["used"], 0)
            self.assertEqual(brain._http_outbound_queue, [])
        finally:
            brain.db.close()

    def test_data_gate_skips_gear_run_in_planner_and_orchestrator(self) -> None:
        r_town = self.db.upsert_room(100, "Town Square", "Knat", visited=True)
        r_next = self.db.upsert_room(101, "Market Street", "Knat", visited=True)
        self.db.upsert_room_exit(from_room_key=r_town, direction="east", to_room_key=r_next, to_vnum=101, verified=True)
        self.db.upsert_skill("Mage", "spell", 15, "identify", 80)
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
            room_key=r_town,
            room_vnum=100,
            room_area="Knat",
        )
        self.db.set_kv("bootstrap_done", True)

        async def fake_transport(cmd: str) -> list[str]:
            if cmd == "east":
                self.db.update_character_vitals(room_key=r_next, room_vnum=101, room_title="Market Street")
                return ["Market Street", "Exits: west."]
            return []

        gate = CommandGate(self.db, fake_transport, clock=self.clock)
        surv = SurvivalPlanner(self.db, gate, clock=self.clock)
        skills = SkillsManager(self.db, gate, surv)
        cat = CatalogueManager(self.db, gate, surv, clock=self.clock)
        eq = EquipmentManager(self.db, gate, surv, catalogue=cat, clock=self.clock)
        # Even if evaluate_gear_run is forced to return a candidate, planner & orchestrator Data Gate must skip it
        eq.evaluate_gear_run = lambda **_kw: {
            "item_name": "a silver ring",
            "upgrade_value": 10.0,
            "source_type": "shop",
            "room_key": r_town,
        }
        mapper = WorldMapper(self.db, gate, clock=self.clock)
        combat = CombatEngine(self.db, gate, surv, cat, clock=self.clock)
        planner = TaskPlanner(self.db, surv, combat, skills, eq)

        plan = planner.plan_next_task(self.db.get_character_state())
        self.assertNotEqual(plan.task_type, "gear_run")
        skips = self.db.get_kv("data_gate_skips", {})
        self.assertEqual(skips.get("gear_run"), "skipped: no item data")

        # Also test orchestrator's direct gear_run branch when a planner returns gear_run
        class _ForcedGearPlanner:
            def plan_next_task(self, _st):
                return PlannedTask(
                    task_type="gear_run",
                    category="equipment",
                    reason="forced test gear_run",
                    target="a silver ring",
                    metadata={"source_type": "shop"},
                )

        orch = BotOrchestrator(
            db=self.db,
            gate=gate,
            survival=surv,
            combat=combat,
            skills=skills,
            equipment=eq,
            mapper=mapper,
            catalogue=cat,
            planner=_ForcedGearPlanner(),
            clock=self.clock,
        )
        orch.start("#botstart")
        res = asyncio.run(orch.step_once())
        self.assertEqual(res["outcome"].get("reason"), "skipped: no item data")
        self.assertEqual(orch.blocked_reason, "skipped: no item data")

    def test_recovery_waiting_hysteresis_safe_room_and_90s_escalation(self) -> None:
        r_safe = self.db.upsert_room(1730, "Avatar of Hilorex", "Academy of Hilorex", visited=True)
        r_regen = self.db.upsert_room(1729, "Magical Room", "Academy of Hilorex", description="Mana regenerates fast here.", visited=True)
        r_danger = self.db.upsert_room(1711, "Ankheg Cavern", "Hobgoblin Keep", visited=True)
        self.db.flag_room_dangerous(r_danger, "Ankheg aggro_on_entry")
        self.db.upsert_room_exit(from_room_key=r_safe, direction="southwest", to_room_key=r_regen, to_vnum=1729, verified=True)
        self.db.upsert_room_exit(from_room_key=r_regen, direction="northeast", to_room_key=r_safe, to_vnum=1730, verified=True)
        self.db.upsert_regen_room(r_regen, area="Academy of Hilorex", room_title="Magical Room", resource_type="mana", regen_multiplier=2.5, source="help")

        self.db.update_character_vitals(
            char_name="Lyra",
            class_name="Mage",
            level=5,
            hp_cur=50,
            hp_max=100,
            resource_type="mana",
            resource_cur=80,
            resource_max=100,
            mv_cur=80,
            mv_max=100,
            room_key=r_safe,
            room_vnum=1730,
            room_area="Academy of Hilorex",
        )

        sent: list[str] = []

        async def fake_transport(cmd: str) -> list[str]:
            sent.append(cmd)
            if cmd == "southwest":
                self.db.update_character_vitals(room_key=r_regen, room_vnum=1729, room_title="Magical Room")
                return ["Magical Room", "Exits: northeast."]
            if cmd == "recall":
                self.db.update_character_vitals(room_key=r_safe, room_vnum=1730, room_title="Avatar of Hilorex")
                return ["Avatar of Hilorex", "Exits: southwest."]
            if cmd in ("rest", "sleep", "stand"):
                return ["Ok."]
            if cmd == "quaff crimson":
                self.db.update_character_vitals(hp_cur=95)
                return ["You quaff a crimson potion and feel healed."]
            return []

        gate = CommandGate(self.db, fake_transport, clock=self.clock)
        surv = SurvivalPlanner(self.db, gate, clock=self.clock)
        mapper = WorldMapper(self.db, gate, clock=self.clock)
        lessons = LessonFixEngine(self.db, gate, clock=self.clock, fixes_report_path=str(self.tmp_dir / "fix.txt"))
        sup = ActivePlaySupervisor(
            self.db,
            gate,
            survival=surv,
            mapper=mapper,
            lesson_engine=lessons,
            clock=self.clock,
        )

        # Waiting strictly permitted ONLY in RECOVERING
        self.assertFalse(sup.may_wait())
        sup.mode = "BLOCKED"
        self.assertFalse(sup.may_wait())
        sup.mode = "RECOVERING"
        self.assertTrue(sup.may_wait())
        sup.mode = "ACTIVE"

        # Unsafe room recalls instead of sleeping
        self.db.update_character_vitals(room_key=r_danger, room_vnum=1711)
        out_unsafe = asyncio.run(sup.run_recovery_cycle(self.db.get_character_state()))
        self.assertEqual(out_unsafe["action"], "recall_to_safe_room")
        self.assertTrue(sup.may_wait())

        # Hysteresis: at 75% HP while recovering (<70% + 10% = 80%), still needs recovery
        self.db.update_character_vitals(hp_cur=75)
        ev_hyst = sup.evaluate_recovery_needed(self.db.get_character_state())
        self.assertTrue(ev_hyst["needs_recovery"])

        # Seed a healing consumable for escalation stage 4
        k_pot = self.db.upsert_item(name="a crimson potion", keywords="crimson,potion", item_type="potion")
        self.db.upsert_consumable(
            item_key=k_pot,
            item_name="a crimson potion",
            keyword="crimson",
            item_type="potion",
            role="healing",
            identified=True,
            count=2,
        )

        # First normal rest cycle at hp=75 captures baseline vitals; then 4 x 90s with zero gain escalate
        out_rest = asyncio.run(sup.run_recovery_cycle(self.db.get_character_state()))
        self.assertEqual(out_rest["action"], "rest")
        actions_seen: list[str] = []
        for _ in range(4):
            self.clock.advance(95.0)
            esc = asyncio.run(sup.run_recovery_cycle(self.db.get_character_state()))
            actions_seen.append(esc["action"])
        self.assertEqual(actions_seen, ["other_regen_source", "recall_hub", "eat_drink", "healing_consumable"])
        self.assertIn("quaff crimson", sent)

        # Above 80% HP exits recovery with stand
        out_done = asyncio.run(sup.run_recovery_cycle(self.db.get_character_state()))
        self.assertEqual(out_done["mode"], "ACTIVE")
        self.assertFalse(sup.may_wait())

    def test_progress_meter_3m_stall_l1_to_l5_and_botwhy_and_report(self) -> None:
        r_town = self.db.upsert_room(100, "Town Square", "Knat", visited=True)
        self.db.upsert_area("Hobgoblin Keep", "1-10 Hobgoblin Keep", rec_min_level=1, rec_max_level=10)
        self.db.update_character_vitals(
            char_name="Dorn",
            class_name="Warrior",
            level=5,
            hp_cur=100,
            hp_max=100,
            mv_cur=100,
            mv_max=100,
            room_key=r_town,
            room_vnum=100,
            room_area="Knat",
        )
        cfg = BotConfig(
            db_path=str(self.tmp_dir / "sup_brain.db"),
            supervisor_report_path=str(self.tmp_dir / "supervisor_report.txt"),
            fixes_report_path=str(self.tmp_dir / "fixes_report.txt"),
        )
        brain = BotBrain(config=cfg, clock=self.clock)
        try:
            brain.db.upsert_room(100, "Town Square", "Knat", visited=True)
            brain.db.update_character_vitals(
                char_name="Dorn",
                class_name="Warrior",
                level=5,
                hp_cur=100,
                hp_max=100,
                mv_cur=100,
                mv_max=100,
                room_key="100::Town Square::Knat",
                room_vnum=100,
                room_area="Knat",
            )
            brain.db.set_kv("bootstrap_done", True)
            sup = brain.supervisor
            sup.update_progress_meter(brain.db.get_character_state())

            # Advance 3 minutes with no progress while ACTIVE -> stalled=True
            self.clock.advance(185.0)
            prog = sup.update_progress_meter(brain.db.get_character_state())
            self.assertTrue(prog["stalled"])

            levels: list[int] = []
            for _ in range(5):
                lad = asyncio.run(
                    sup.run_course_correction_ladder(
                        brain.db.get_character_state(),
                        trigger_reason="stalled_3m",
                        failed_task="hunt:goblin",
                    )
                )
                levels.append(lad["ladder_level"])
            self.assertEqual(levels, [1, 2, 3, 4, 5])
            self.assertEqual(sup.mode, "BLOCKED")
            self.assertIn("L5_safe_fallback", sup.blocked_reason)
            self.assertTrue(Path(cfg.supervisor_report_path).exists())
            rep_txt = Path(cfg.supervisor_report_path).read_text(encoding="utf-8")
            self.assertIn("SUPERVISOR REPORT", rep_txt)

            # 15m periodic report trigger
            self.clock.advance(905.0)
            self.assertIsNotNone(sup.maybe_write_periodic_report())

            # #botwhy via bridge control emits last 10 decisions & lessons
            emitted: list[dict] = []

            async def fake_write(payload: dict) -> None:
                emitted.append(payload)

            brain._write_json = fake_write  # type: ignore[method-assign]
            asyncio.run(brain._handle_bridge_message({"type": "control", "action": "botwhy"}))
            self.assertEqual(len(emitted), 1)
            self.assertEqual(emitted[0]["type"], "why")
            self.assertEqual(emitted[0]["action"], "botwhy")
            self.assertIn("decisions", emitted[0])
            self.assertIn("lessons", emitted[0])
            self.assertIn("Last", emitted[0]["summary"])
        finally:
            brain.db.close()

    def test_lesson_fix_engine_avoidance_exploration_seed_rules_promotion_and_demotion(self) -> None:
        fixes_path = str(self.tmp_dir / "fixes_report.txt")
        sent: list[str] = []

        async def fake_transport(cmd: str) -> list[str]:
            sent.append(cmd)
            if cmd == "get hilorex chest":
                return ["You do not see that here."]
            if cmd == "get visor chest":
                return ["You get The Visor of Hilorex from a chest of armor."]
            return []

        gate = CommandGate(self.db, fake_transport, clock=self.clock)
        surv = SurvivalPlanner(self.db, gate, clock=self.clock)
        cat = CatalogueManager(self.db, gate, surv, clock=self.clock)
        # Never pick random exploration in deterministic assertions except when explicitly tested
        lessons = LessonFixEngine(
            self.db,
            gate,
            clock=self.clock,
            rng=random.Random(42),
            fixes_report_path=fixes_path,
        )
        eq = EquipmentManager(self.db, gate, surv, catalogue=cat, clock=self.clock)
        eq.lessons = lessons

        st = {"class_name": "Warrior", "level": 1, "room_area": "Academy of Hilorex", "room_key": "1731::Chest::Academy"}
        ctx = lessons.build_context_key(task_type="starter_chest", player_state=st, room_or_step="The Visor of Hilorex")

        # 3 failures with 0 successes -> avoided for 30 minutes
        for _ in range(3):
            lessons.record_outcome(ctx, "kw:hilorex", "missing_keyword", success=False)
        avoid, _ = lessons.should_avoid(ctx, "kw:hilorex")
        self.assertTrue(avoid)

        chosen = lessons.choose_action(ctx, ["kw:hilorex", "kw:visor"])
        self.assertEqual(chosen, "kw:visor")

        # After 30 minutes, avoidance expires
        self.clock.advance(1805.0)
        avoid_after, _ = lessons.should_avoid(ctx, "kw:hilorex")
        self.assertFalse(avoid_after)

        # In danger or low HP, never explores untested option over proven winner
        lessons.record_outcome(ctx, "kw:visor", "ok", success=True)
        lessons_always_explore = LessonFixEngine(self.db, gate, clock=self.clock, fixes_report_path=fixes_path)
        lessons_always_explore.explore_alt_prob = 1.0
        self.assertEqual(
            lessons_always_explore.choose_action(ctx, ["kw:visor", "kw:untested"], in_danger=True),
            "kw:visor",
        )
        self.assertEqual(
            lessons_always_explore.choose_action(ctx, ["kw:visor", "kw:untested"], low_hp=True),
            "kw:visor",
        )

        # Verify all 6 seeded fix rules work
        r_room = self.db.upsert_room(200, "Maze", "Keep", visited=True)
        self.db.upsert_room_exit(from_room_key=r_room, direction="north", to_room_key="201::X::Keep", to_vnum=201, verified=True)
        f1 = lessons.apply_fix("You do not see that here.", context={"keyword_candidates": ["hilorex", "visor"], "failed_keyword": "hilorex"})
        f2 = lessons.apply_fix("Alas, you cannot go that way.", context={"room_key": r_room, "direction": "north"})
        self.db.set_kv("active_hunt_target", "orc")
        f3 = lessons.apply_fix("They aren't here.")
        f4 = lessons.apply_fix("That scroll is far too complex for you to comprehend.", context={"item_key": "item::scroll_of_fireball"})
        f5 = lessons.apply_fix("You can't carry that much weight.")
        f6 = lessons.apply_fix("PROMPT FORMAT NOT RECOGNISED", context={"prompt": "[weird]"})
        for fx in (f1, f2, f3, f4, f5, f6):
            self.assertIsNotNone(fx)
            self.assertTrue(fx["worked"])
        self.assertEqual(f1["next_keyword"], "visor")
        self.assertIsNone(self.db.get_kv("active_hunt_target"))
        self.assertTrue(bool(self.db.get_kv("carry_relief_needed")))
        self.assertTrue(bool(self.db.get_kv("tolerant_prompt_mode")))

        # Learned fix promotes after 2 successes, demotes after 3 failures
        u1 = lessons.record_learned_fix(rule_id="learn_door", trigger_pattern="it is locked", fix_action="unlock_door", worked=True)
        self.assertEqual(u1["active"], 0)
        u2 = lessons.record_learned_fix(rule_id="learn_door", trigger_pattern="it is locked", fix_action="unlock_door", worked=True)
        self.assertEqual(u2["active"], 1)
        for _ in range(3):
            u_fail = lessons.record_learned_fix(rule_id="learn_door", trigger_pattern="it is locked", fix_action="unlock_door", worked=False)
        self.assertEqual(u_fail["active"], 0)
        self.assertTrue(Path(fixes_path).exists())
        _ = eq

    def test_30m_simulated_fresh_start_session(self) -> None:
        # 1800s simulated fresh-start session:
        # - Starts at level 1 with no gear at Magical Room (#1729)
        # - Completes starter chest (#1731) + Gurg (#1732)
        # - Moves to Keep western wing (#1608), kills >= 3 orc thieves, rests when low HP
        # - Asserts >=85% non-recovering time is ACTIVE, all commands via CommandGate, no >3 repeats in 30s
        cfg = BotConfig(
            db_path=str(self.tmp_dir / "sim30m.db"),
            bootstrap_report_path=str(self.tmp_dir / "boot30m.txt"),
            supervisor_report_path=str(self.tmp_dir / "sup30m.txt"),
            fixes_report_path=str(self.tmp_dir / "fix30m.txt"),
            knowledge_report_path=str(self.tmp_dir / "know30m.txt"),
        )
        db = BotDatabase(cfg.db_path)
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
            r_west = db.upsert_room(
                1608,
                "Northern Outer Courtyard - West Wing",
                "Hobgoblin Keep",
                description="Orc thieves sneak along the western wall.",
                visited=True,
            )
            db.upsert_room_exit(from_room_key=r_magic, direction="northeast", to_room_key=r_avatar, to_vnum=1730, verified=True)
            db.upsert_room_exit(from_room_key=r_avatar, direction="southwest", to_room_key=r_magic, to_vnum=1729, verified=True)
            db.upsert_room_exit(from_room_key=r_avatar, direction="northeast", to_room_key=r_chest, to_vnum=1731, verified=True)
            db.upsert_room_exit(from_room_key=r_chest, direction="southwest", to_room_key=r_avatar, to_vnum=1730, verified=True)
            db.upsert_room_exit(from_room_key=r_chest, direction="northeast", to_room_key=r_smithy, to_vnum=1732, verified=True)
            db.upsert_room_exit(from_room_key=r_smithy, direction="southwest", to_room_key=r_chest, to_vnum=1731, verified=True)
            db.upsert_room_exit(from_room_key=r_avatar, direction="north", to_room_key=r_west, to_vnum=1608, verified=True)
            db.upsert_room_exit(from_room_key=r_west, direction="south", to_room_key=r_avatar, to_vnum=1730, verified=True)

            db.conn.execute(
                "UPDATE rooms SET mobs_seen_json = ? WHERE room_key = ?",
                (json.dumps(["An orc thief is sneaking around here."]), r_west),
            )
            db.upsert_regen_room(r_magic, area="Academy of Hilorex", room_title="Magical Room", resource_type="mana", regen_multiplier=2.5, source="help")
            db.update_character_vitals(
                char_name="FreshBot",
                class_name="Warrior",
                level=1,
                hp_cur=40,
                hp_max=40,
                resource_type="mana",
                resource_cur=100,
                resource_max=100,
                mv_cur=100,
                mv_max=100,
                xp_cur=0,
                xp_needed=1000,
                room_key=r_magic,
                room_vnum=1729,
                room_area="Academy of Hilorex",
                practice_points=0,
            )
            db.set_kv("hilorex_say_no_done", True)
            db.set_kv("recall_room_key", r_avatar)

            has_gurg_weapon = [False]
            wielded = [False]
            kills = [0]
            cmd_events: list[tuple[float, str]] = []

            async def fake_sleep(dur: float) -> None:
                self.clock.advance(dur)

            async def fake_transport(cmd: str) -> list[str]:
                self.clock.advance(8.0)
                cmd_events.append((self.clock(), cmd))
                st = db.get_character_state()
                rk = st.get("room_key")

                if cmd == "help start":
                    return ["Welcome! Say I need a weapon to Gurg, bow to Hilorex."]
                if cmd == "help slash":
                    return ["Slash skill governs swords."]
                if cmd == "help recall":
                    return ["Syntax: recall | recall set"]
                if cmd == "recall set":
                    return ["Choose: 1 -- Hilorex"]
                if cmd == "1":
                    return ["Recall point set to: 1 -- Hilorex."]
                if cmd == "bow":
                    return ["You bow before Hilorex."]
                if cmd == "look":
                    if rk == r_west:
                        return ["Northern Outer Courtyard - West Wing", "An orc thief is sneaking around here.", "Exits: south."]
                    if rk == r_avatar:
                        return ["Avatar of Hilorex", "Exits: northeast southwest north."]
                    if rk == r_magic:
                        return ["Magical Room", "Mana regenerates fast here.", "Exits: northeast."]
                    if rk == r_chest:
                        return ["Plain Underground Room, before the Smithy", "A chest full of armor lies open.", "Exits: northeast southwest."]
                    if rk == r_smithy:
                        return ["Hilorex's Smithy", "A huge Cyclopean blacksmith is here forging weapons and armor.", "Exits: southwest."]
                if cmd == "recall":
                    db.update_character_vitals(room_key=r_avatar, room_vnum=1730, room_area="Academy of Hilorex")
                    return ["Avatar of Hilorex", "Exits: northeast southwest north."]
                if cmd == "northeast":
                    if rk == r_magic:
                        db.update_character_vitals(room_key=r_avatar, room_vnum=1730)
                        return ["Avatar of Hilorex", "Exits: northeast southwest north."]
                    if rk == r_avatar:
                        db.update_character_vitals(room_key=r_chest, room_vnum=1731)
                        return ["Plain Underground Room, before the Smithy", "A chest full of armor lies open.", "Exits: northeast southwest."]
                    if rk == r_chest:
                        db.update_character_vitals(room_key=r_smithy, room_vnum=1732)
                        return ["Hilorex's Smithy", "A huge Cyclopean blacksmith is here forging weapons and armor.", "Exits: southwest."]
                if cmd == "southwest":
                    if rk == r_smithy:
                        db.update_character_vitals(room_key=r_chest, room_vnum=1731)
                        return ["Plain Underground Room, before the Smithy", "Exits: northeast southwest."]
                    if rk == r_chest:
                        db.update_character_vitals(room_key=r_avatar, room_vnum=1730)
                        return ["Avatar of Hilorex", "Exits: northeast southwest north."]
                    if rk == r_avatar:
                        db.update_character_vitals(room_key=r_magic, room_vnum=1729)
                        return ["Magical Room", "Mana regenerates fast here.", "Exits: northeast."]
                if cmd == "north" and rk == r_avatar:
                    db.update_character_vitals(room_key=r_west, room_vnum=1608, room_area="Hobgoblin Keep")
                    return ["Northern Outer Courtyard - West Wing", "An orc thief is sneaking around here.", "Exits: south."]
                if cmd == "south" and rk == r_west:
                    db.update_character_vitals(room_key=r_avatar, room_vnum=1730, room_area="Academy of Hilorex")
                    return ["Avatar of Hilorex", "Exits: northeast southwest north."]
                if cmd == "look in chest":
                    return [
                        "a chest of armor contains:",
                        "     (4) leather leggings",
                        "     (4) an iron breastplate",
                        "     (4) a pair of leather gloves",
                    ]
                if cmd.startswith("get "):
                    return [f"You get {cmd.split()[1]} from a chest of armor."]
                if cmd.startswith("wear "):
                    return ["You wear it."]
                if cmd == "say I need a weapon":
                    has_gurg_weapon[0] = True
                    return ["Gurg hands you a steel longsword."]
                if cmd == "inventory":
                    return ["You are carrying:", "  a steel longsword"] if has_gurg_weapon[0] else ["You are carrying:"]
                if cmd.startswith("wield "):
                    wielded[0] = True
                    return ["You wield a steel longsword."]
                if cmd == "equipment":
                    res = ["You are using:", "<worn on body>      an iron breastplate"]
                    if wielded[0]:
                        res.append("<wielded>           a steel longsword")
                    return res
                if cmd.startswith("examine "):
                    return ["a steel longsword is a slash weapon."]
                if cmd.startswith("consider "):
                    return ["The orc thief is an easy match for you."]
                if cmd.startswith("kill "):
                    kills[0] += 1
                    cur_hp = int(db.get_character_state().get("hp_cur") or 40)
                    new_hp = max(12, cur_hp - 18)
                    new_xp = int(db.get_character_state().get("xp_cur") or 0) + 150
                    db.update_character_vitals(hp_cur=new_hp, xp_cur=new_xp)
                    db.record_kill("orc thief", r_west, 1608, "Hobgoblin Keep", xp_gained=150, time_to_kill_sec=6.0)
                    return ["The orc thief is DEAD!!", "You receive 150 experience points."]
                if cmd in ("rest", "sleep"):
                    db.update_character_vitals(hp_cur=40, resource_cur=100, mv_cur=100)
                    return ["You rest and feel much better."]
                if cmd == "stand":
                    return ["You stand up."]
                return ["Ok."]

            gate = CommandGate(db, fake_transport, clock=self.clock)
            surv = SurvivalPlanner(db, gate, clock=self.clock)
            skills = SkillsManager(db, gate, surv)
            cat = CatalogueManager(db, gate, surv, clock=self.clock)
            eq = EquipmentManager(db, gate, surv, catalogue=cat, clock=self.clock)
            mapper = WorldMapper(db, gate, clock=self.clock, catalogue=cat)
            bosses = BossEngine(db, gate, surv, skills=skills, clock=self.clock)
            combat = CombatEngine(db, gate, surv, catalogue=cat, bosses=bosses, clock=self.clock)
            lessons = LessonFixEngine(db, gate, clock=self.clock, fixes_report_path=cfg.fixes_report_path)
            hunting = HuntingManager(db, gate, bosses=bosses, combat=combat, skills=skills, lessons=lessons)
            boot = BootstrapManager_for_test(db, gate, mapper, eq, skills, surv, self.clock, self.tmp_dir, sleep_fn=fake_sleep)
            sup = ActivePlaySupervisor(
                db,
                gate,
                survival=surv,
                mapper=mapper,
                hunting=hunting,
                equipment=eq,
                skills=skills,
                bootstrap=boot,
                combat=combat,
                lesson_engine=lessons,
                config=cfg,
                clock=self.clock,
            )
            planner = TaskPlanner(db, surv, combat, skills, eq, mapper=mapper, bosses=bosses, catalogue=cat, hunting=hunting, supervisor=sup)
            orch = BotOrchestrator(
                db=db,
                gate=gate,
                survival=surv,
                combat=combat,
                skills=skills,
                equipment=eq,
                mapper=mapper,
                catalogue=cat,
                planner=planner,
                bootstrap=boot,
                hunting=hunting,
                supervisor=sup,
                clock=self.clock,
            )
            orch.start("#botstart")

            # Run orchestrator cycles until simulated 30 minutes (1800s) elapse
            start_ts = self.clock()
            async def run_sim() -> None:
                while (self.clock() - start_ts) < 1800.0:
                    await orch.step_once()
                    self.clock.advance(12.0)

            asyncio.run(run_sim())
            sup._accumulate_mode_time()

            # Checks: >=3 kills, equipped gear & starter weapon, CommandGate logs all cmds
            self.assertGreaterEqual(kills[0], 3)
            self.assertTrue(bool(db.get_kv("bootstrap_done")))
            self.assertGreaterEqual(len(db.get_equipped_gear()), 2)
            self.assertEqual(len(db.get_starter_weapons("Warrior")), 1)

            non_rec = max(0.001, sup._active_seconds + sup._blocked_seconds)
            active_pct = sup._active_seconds / non_rec
            self.assertGreaterEqual(active_pct, 0.85)

            # Verify no command repeated > 3 times in any 30-second sliding window
            for i, (ts_i, cmd_i) in enumerate(cmd_events):
                if cmd_i in ("look",):
                    continue
                same_in_30s = sum(1 for ts_j, cmd_j in cmd_events if cmd_j == cmd_i and 0.0 <= (ts_j - ts_i) <= 30.0)
                self.assertLessEqual(same_in_30s, 3, msg=f"Command '{cmd_i}' repeated {same_in_30s}x within 30s")

            logged_cmds = db.conn.execute("SELECT COUNT(*) AS c FROM command_log").fetchone()["c"]
            self.assertGreaterEqual(logged_cmds, len(cmd_events))
        finally:
            db.close()

    def test_lesson_avoidance_restart_and_legacy_monotonic_compatibility(self) -> None:
        import time as _time
        from datetime import datetime, timezone

        wall = FakeClock(1_750_000_000.0)
        mono1 = FakeClock(90_000.0)
        fixes_path = str(self.tmp_dir / "fixes_restart.txt")

        async def noop(_cmd: str) -> list[str]:
            return []

        gate1 = CommandGate(self.db, noop, clock=mono1)
        lessons1 = LessonFixEngine(
            self.db, gate1, clock=mono1, wall_clock=wall, fixes_report_path=fixes_path
        )
        ctx = "hunt|keep|1600::hall|warrior|1-5"
        for _ in range(3):
            lessons1.record_outcome(ctx, "kw:bad", "failed", success=False)

        row = self.db.get_lesson(ctx, "kw:bad")
        self.assertIsNotNone(row)
        self.assertAlmostEqual(float(row["expires"]), 1_750_001_800.0, places=2)

        # Simulated process restart: monotonic clock resets from 90,000 -> 10.0
        mono2 = FakeClock(10.0)
        wall.advance(600.0)
        gate2 = CommandGate(self.db, noop, clock=mono2)
        lessons2 = LessonFixEngine(
            self.db, gate2, clock=mono2, wall_clock=wall, fixes_report_path=fixes_path
        )
        avoid_mid, _ = lessons2.should_avoid(ctx, "kw:bad")
        self.assertTrue(avoid_mid)

        wall.advance(1205.0)  # total 1805s > 1800s
        avoid_exp, _ = lessons2.should_avoid(ctx, "kw:bad")
        self.assertFalse(avoid_exp)

        # Legacy monotonic expires (< 1e9) with recent last_seen -> bounded by last_seen + avoid_duration_sec
        recent_iso = datetime.fromtimestamp(wall() - 600.0, tz=timezone.utc).isoformat()
        self.db.conn.execute(
            """
            INSERT INTO lessons (context_key, action, outcome, success_count, fail_count, last_seen, adjustment, expires)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (ctx, "kw:legacy_recent", "failed", 0, 3, recent_iso, None, 2500.0),
        )
        self.db.conn.commit()
        avoid_leg, _ = lessons2.should_avoid(ctx, "kw:legacy_recent")
        self.assertTrue(avoid_leg)
        wall.advance(1205.0)
        avoid_leg_after, _ = lessons2.should_avoid(ctx, "kw:legacy_recent")
        self.assertFalse(avoid_leg_after)

        # Legacy monotonic expires with unparseable last_seen OR absurdly inflated expires -> does NOT extend
        self.db.conn.execute(
            """
            INSERT INTO lessons (context_key, action, outcome, success_count, fail_count, last_seen, adjustment, expires)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (ctx, "kw:legacy_bad", "failed", 0, 3, "bad-iso", None, 2500.0),
        )
        self.db.conn.execute(
            """
            INSERT INTO lessons (context_key, action, outcome, success_count, fail_count, last_seen, adjustment, expires)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (ctx, "kw:inflated", "failed", 0, 3, "bad-iso", None, 9_999_999_999.0),
        )
        self.db.conn.commit()
        self.assertFalse(lessons2.should_avoid(ctx, "kw:legacy_bad")[0])
        self.assertFalse(lessons2.should_avoid(ctx, "kw:inflated")[0])

        # Production default clock=time.monotonic persists UTC timestamps in lessons & supervisor_events
        sup_prod = ActivePlaySupervisor(self.db, gate2, clock=_time.monotonic)
        sup_prod.lessons.record_outcome(ctx, "kw:prod", "failed", success=False)
        sup_prod.record_decision(reason="prod_check")
        prod_lesson = self.db.get_lesson(ctx, "kw:prod")
        self.assertGreaterEqual(float(prod_lesson["expires"]), 1_000_000_000.0)
        evts = self.db.get_supervisor_events(limit=1)
        self.assertGreaterEqual(float(evts[0]["ts"]), 1_000_000_000.0)


def BootstrapManager_for_test(db, gate, mapper, eq, skills, surv, clock, tmp_dir, sleep_fn=None):
    from dod_bot_pkg.bootstrap import BootstrapManager

    async def _fast_sleep(dur: float) -> None:
        if hasattr(clock, "advance"):
            clock.advance(dur)

    return BootstrapManager(
        db,
        gate,
        mapper,
        eq,
        skills,
        surv,
        clock=clock,
        sleep_fn=sleep_fn or _fast_sleep,
        report_path=str(Path(tmp_dir) / "bootstrap_report.txt"),
    )


if __name__ == "__main__":
    unittest.main()
