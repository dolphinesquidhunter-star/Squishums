import asyncio
import tempfile
import unittest
from pathlib import Path
from typing import Any, Optional

from dod_bot_pkg.area_readiness import AreaReadinessManager
from dod_bot_pkg.bosses import BossEngine
from dod_bot_pkg.catalogue import CatalogueManager
from dod_bot_pkg.combat import CombatEngine
from dod_bot_pkg.command_gate import CommandGate
from dod_bot_pkg.config import BotConfig
from dod_bot_pkg.crawler import MasterCrawler
from dod_bot_pkg.db import BotDatabase
from dod_bot_pkg.equipment import EquipmentManager
from dod_bot_pkg.ladder import AreaLadderManager, KnatSurveyManager
from dod_bot_pkg.mapper import WorldMapper
from dod_bot_pkg.orchestrator import BotOrchestrator
from dod_bot_pkg.planner import TaskPlanner
from dod_bot_pkg.skills import SkillsManager
from dod_bot_pkg.supervisor import ActivePlaySupervisor, LessonFixEngine
from dod_bot_pkg.supplies import SuppliesManager
from dod_bot_pkg.survival import SurvivalPlanner


class FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.t = start

    def __call__(self) -> float:
        return self.t

    def advance(self, dt: float) -> float:
        self.t += dt
        return self.t


class TestCrashSpinloopAndCrawlerFixes(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self.tmp.name)
        self.clock = FakeClock()
        self.db = BotDatabase(self.tmp_dir / "test.db")

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def test_unknown_hp_max_no_rest_stand_loop_and_no_100hp_boss_fallback(self) -> None:
        # Starter char with prompt <26hp ...> -> hp_cur=26, hp_max=None (and no combat_logs)
        self.db.update_character_vitals(
            char_name="Novice",
            class_name="Warrior",
            level=1,
            hp_cur=26,
            hp_max=None,
            mv_cur=100,
            mv_max=None,
            room_area="Academy of Hilorex",
        )
        gate = CommandGate(self.db, lambda _c: asyncio.sleep(0, result=[]), clock=self.clock)
        surv = SurvivalPlanner(self.db, gate, clock=self.clock)
        eq = EquipmentManager(self.db, gate, surv, clock=self.clock)
        arm = AreaReadinessManager(self.db, equipment=eq, survival=surv)
        sup = ActivePlaySupervisor(self.db, gate, survival=surv, clock=self.clock)
        bosses = BossEngine(self.db, gate, surv, clock=self.clock)

        # Unknown hp_max must fail closed for leveling; never invent hp_max=100 or
        # use current HP alone as proof that two pulls are safe. Recovery remains
        # separate: unknown vitals do not create a needless rest/stand loop.
        res_eval = arm.evaluate_resources_to_continue_leveling("Academy of Hilorex", "practice dummy")
        rec_eval = sup.evaluate_recovery_needed(self.db.get_character_state())
        self.assertFalse(res_eval["continue"])
        self.assertEqual(res_eval["recommended_action"], "alert_prompt_max_hp")
        self.assertIn("hp_unknown", res_eval["reasons"])
        self.assertFalse(rec_eval["needs_recovery"])

        # Same fail-closed behavior when the prompt reports hp_max == 0.
        self.db.update_character_vitals(hp_cur=26, hp_max=0)
        res_eval0 = arm.evaluate_resources_to_continue_leveling("Academy of Hilorex", "practice dummy")
        self.assertFalse(res_eval0["continue"])
        self.assertEqual(res_eval0["recommended_action"], "alert_prompt_max_hp")

        # Current HP magnitude cannot make an unknown maximum safe.
        for unknown_hp in (1, 50, 100):
            self.db.update_character_vitals(hp_cur=unknown_hp, hp_max=None)
            unknown_eval = arm.evaluate_resources_to_continue_leveling("Academy of Hilorex", "practice dummy")
            self.assertFalse(unknown_eval["continue"], f"hp_cur={unknown_hp}")
            self.assertEqual(unknown_eval["recommended_action"], "alert_prompt_max_hp")

        # BossEngine must NOT treat hp_cur=26 as 26/100=0.26 and panic-flee
        surv_dec = bosses.decide_survival_action(mob_name="a small rat", fight_max_burst=0)
        self.assertEqual(surv_dec["action"], "fight")
        self.assertEqual(surv_dec["hp_pct"], 1.0)

        # When combat_logs show actual damage taken (e.g. 20 dmg) exceeding hp_cur=15, it MUST trigger rest
        self.db.update_character_vitals(hp_cur=15, hp_max=None)
        self.db.insert_combat_log(
            mob_name="practice dummy",
            room_key="1::Hall::Academy of Hilorex",
            room_vnum=1,
            area="Academy of Hilorex",
            actions=["kill dummy"],
            damage_dealt_events=2,
            damage_taken=20,
            resource_type="mana",
            resource_used=0,
            resource_gained=0,
            time_to_kill_sec=2.0,
            rounds=2,
            xp_gained=50,
            result="victory",
        )
        res_dmg = arm.evaluate_resources_to_continue_leveling("Academy of Hilorex", "practice dummy")
        self.assertFalse(res_dmg["continue"])
        self.assertNotEqual(res_dmg["recommended_action"], "continue")

    def test_score_equipped_gear_with_item_key_no_typeerror(self) -> None:
        self.db.update_character_vitals(char_name="Kaelen", class_name="Warrior", level=5, hp_cur=80, hp_max=80)
        sword_key = self.db.upsert_item(
            name="a steel training blade",
            keywords="steel training blade",
            item_type="weapon",
            wear_location="wield",
            level=3,
            stats=[("Damage", "4-10"), ("Hitroll", "+2"), ("Damroll", "+1")],
            raw_identify_text="Object 'a steel training blade' is type weapon, wear wield.\nDamage is 4 to 10 (average 7).",
        )
        self.db.upsert_equipped_gear(
            slot="wield",
            item_name="a steel training blade",
            keyword="blade",
            score=25.0,
            item_key=sword_key,
        )

        gate = CommandGate(self.db, lambda _c: asyncio.sleep(0, result=[]), clock=self.clock)
        surv = SurvivalPlanner(self.db, gate, clock=self.clock)
        eq = EquipmentManager(self.db, gate, surv, clock=self.clock)
        arm = AreaReadinessManager(self.db, equipment=eq, survival=surv)

        equipped = self.db.get_equipped_gear()
        score = arm._score_equipped_gear(equipped)
        self.assertGreater(score, 0.0)
        self.assertAlmostEqual(score, round(eq.score_item(sword_key).score, 2), places=2)

        rep = arm.evaluate_area_for_mapping("Academy of Hilorex")
        self.assertTrue(rep.details["has_wield"])
        self.assertGreater(rep.details["gear_score"], 0.0)

    def test_crawler_own_class_slist_never_refused_wrong_class_and_caps_retries(self) -> None:
        self.db.update_character_vitals(char_name="Dorn", class_name="Warrior", level=5)
        slist_calls = 0

        async def transport(cmd: str) -> list[str]:
            nonlocal slist_calls
            if cmd == "slist Warrior":
                slist_calls += 1
                # Simulated empty / unparsed live output for own class
                return []
            if cmd == "commands":
                return ["look score"]
            if cmd == "help class":
                return ["0 Warrior"]
            if cmd == "hlist 0 100":
                return ["0 LOOK", "0 SCORE"]
            if cmd.startswith("slist "):
                return ["You cannot view another class's skill list."]
            return [f"Help for {cmd}"]

        gate = CommandGate(self.db, transport, clock=self.clock)
        crawler = MasterCrawler(self.db, gate, is_stopped=lambda: False)

        # Essential crawl tries slist Warrior once (attempt 1)
        asyncio.run(crawler.run_essential_crawl())
        row = self.db.conn.execute(
            "SELECT status, attempts FROM class_crawl_status WHERE class_name = 'Warrior'"
        ).fetchone()
        self.assertNotEqual(row["status"], "refused_wrong_class")
        self.assertEqual(int(row["attempts"]), 1)

        # Simulate crawling everything else + retrying remaining crawl
        for _ in range(10):
            res = asyncio.run(crawler.crawl_remaining_step(max_items=50))
            if res["done"] or res["advanced"] == 0:
                break

        row2 = self.db.conn.execute(
            "SELECT status, attempts FROM class_crawl_status WHERE class_name = 'Warrior'"
        ).fetchone()
        self.assertNotEqual(row2["status"], "refused_wrong_class")
        self.assertLessEqual(int(row2["attempts"]), 2)
        self.assertLessEqual(slist_calls, 2)
        # Must NOT stay pending forever
        self.assertEqual(self.db.get_classes_to_crawl("Warrior"), [])
        self.assertFalse(crawler.has_pending_background_crawl())

    def test_crawler_essential_crawl_fast_minimal_and_trickles_remaining(self) -> None:
        self.db.update_character_vitals(char_name="Archmage", class_name="Mage", level=25)
        for idx in range(12):
            self.db.upsert_skill("Mage", "spell", idx + 1, f"spell_{idx}", 95)

        sent: list[str] = []

        async def transport(cmd: str) -> list[str]:
            sent.append(cmd)
            if cmd == "commands":
                return ["look score"]
            if cmd == "slist Mage":
                return ["Spell 1: spell_0 (95%)"]
            if cmd == "hlist 0 100":
                return ["0 LOOK"]
            if cmd.startswith("slist "):
                return ["You cannot view another class's skill list."]
            if cmd == "areas":
                return ["{ 1 10} Roysten Midgaard"]
            if cmd in ("deities", "quests", "clans", "socials"):
                return ["None listed"]
            return [f"Help for {cmd}"]

        gate = CommandGate(self.db, transport, clock=self.clock)
        crawler = MasterCrawler(self.db, gate, is_stopped=lambda: False)
        asyncio.run(crawler.run_essential_crawl())

        # Essential crawl must stay minimal: commands + slist <class>, NOT world indexes or hlist or all 12 skills
        self.assertIn("commands", sent)
        self.assertIn("slist Mage", sent)
        self.assertNotIn("areas", sent)
        self.assertNotIn("deities", sent)
        self.assertNotIn("quests", sent)
        self.assertNotIn("hlist 0 100", sent)
        skill_helps_during_essential = [c for c in sent if c.startswith("help SPELL_")]
        self.assertLessEqual(len(skill_helps_during_essential), 5)
        self.assertTrue(crawler.has_pending_background_crawl())

        # Remaining steps trickle the rest cleanly
        asyncio.run(crawler.run_remaining_crawl())
        self.assertIn("areas", sent)
        self.assertIn("deities", sent)
        self.assertIn("quests", sent)
        self.assertFalse(crawler.has_pending_background_crawl())

    def test_data_gate_skips_logged_and_written_only_on_change(self) -> None:
        r1 = self.db.upsert_room(100, "Square", "Knat", visited=True)
        self.db.upsert_room_exit(r1, "east", verified=False)
        self.db.update_character_vitals(
            char_name="Dorn", class_name="Warrior", level=1, hp_cur=30, hp_max=30,
            mv_cur=100, mv_max=100, practice_points=0, room_key=r1, room_vnum=100, room_area="Knat",
        )
        self.db.set_kv("bootstrap_done", True)

        gate = CommandGate(self.db, lambda _c: asyncio.sleep(0, result=[]), clock=self.clock)
        surv = SurvivalPlanner(self.db, gate, clock=self.clock)
        skills = SkillsManager(self.db, gate, surv)
        eq = EquipmentManager(self.db, gate, surv, clock=self.clock)
        sup = SuppliesManager(self.db, gate, equipment=eq, auto_seed=False)
        bosses = BossEngine(self.db, gate, surv, skills=skills, clock=self.clock)
        combat = CombatEngine(self.db, gate, surv, None, clock=self.clock)
        planner = TaskPlanner(self.db, surv, combat, skills, eq, supplies=sup, bosses=bosses)

        orig_set_kv = self.db.set_kv
        skip_writes: list[Any] = []

        def spy_set_kv(key: str, value: Any) -> None:
            if key == "data_gate_skips":
                skip_writes.append(value)
            orig_set_kv(key, value)

        self.db.set_kv = spy_set_kv  # type: ignore[method-assign]

        for _ in range(10):
            planner.plan_next_task(self.db.get_character_state())
            bosses.can_run_boss_readiness()
            sup.can_charisma_swap()

        # Exactly 1 write per gate name ("gear_run", "boss_readiness", "charisma_swap"), NOT 10 writes each!
        self.assertEqual(len(skip_writes), 3)

    def test_planner_never_schedules_identify_when_not_identify_capable(self) -> None:
        r1 = self.db.upsert_room(100, "Square", "Knat", visited=True)
        self.db.upsert_room_exit(r1, "north", verified=False)
        self.db.update_character_vitals(
            char_name="Dorn", class_name="Warrior", level=3, hp_cur=40, hp_max=40,
            mv_cur=100, mv_max=100, practice_points=0, room_key=r1, room_vnum=100, room_area="Knat",
        )
        self.db.set_kv("bootstrap_done", True)
        self.db.set_kv("unidentified_items_flagged", ["glowing sword"])

        gate = CommandGate(self.db, lambda _c: asyncio.sleep(0, result=[]), clock=self.clock)
        surv = SurvivalPlanner(self.db, gate, clock=self.clock)
        skills = SkillsManager(self.db, gate, surv)
        eq = EquipmentManager(self.db, gate, surv, clock=self.clock)
        combat = CombatEngine(self.db, gate, surv, None, clock=self.clock)
        planner = TaskPlanner(self.db, surv, combat, skills, eq)

        self.assertFalse(eq.is_identify_capable())
        plan = planner.plan_next_task(self.db.get_character_state())
        self.assertFalse(plan.task_type == "equipment" and (plan.metadata or {}).get("action") == "identify")

    def test_training_supplies_knat_service_cooldown_when_unexecutable(self) -> None:
        r_keep = self.db.upsert_room(1, "Keep Entrance", "Hobgoblin Keep", visited=True)
        r_knat_bs = self.db.upsert_room(200, "Knat Blacksmith", "Knat", visited=True)
        r_knat_shop = self.db.upsert_room(201, "Nestor Shop", "Knat", visited=True)
        # Disconnected: NO path from r_keep to r_knat_* and NO trainer mapped!
        self.db.upsert_knat_entity(
            entity_key="blacksmith::200",
            name="Blacksmith",
            role="blacksmith",
            room_key=r_knat_bs,
            room_vnum=200,
        )
        self.db.upsert_skill("Warrior", "weapon", 1, "slash", 95)
        self.db.upsert_help_topic(
            "PRACTICE",
            min_level=0,
            aliases=["PRACTICE"],
            keywords_raw="PRACTICE",
            body_plain="Practice teaches skills.",
        )
        self.db.upsert_consumable(
            item_key="scroll_wehesl", item_name="a scroll reading 'wehesl'", keyword="wehesl",
            item_type="scroll", role="healing", source_type="shop", source_name="Nestor",
            source_room_key=r_knat_shop, price=15, count=0,
        )
        self.db.update_character_vitals(
            char_name="Dorn", class_name="Warrior", level=2, gold=50, hp_cur=40, hp_max=40,
            mv_cur=100, mv_max=100, practice_points=5, train_points=0,
            room_key=r_keep, room_vnum=1, room_area="Hobgoblin Keep",
        )
        self.db.set_kv("bootstrap_done", True)
        self.db.set_kv("repair_needed", True)

        gate = CommandGate(self.db, lambda _c: asyncio.sleep(0, result=[]), clock=self.clock)
        surv = SurvivalPlanner(self.db, gate, clock=self.clock)
        skills = SkillsManager(self.db, gate, surv)
        eq = EquipmentManager(self.db, gate, surv, clock=self.clock)
        sup = SuppliesManager(self.db, gate, equipment=eq, auto_seed=False)
        knat = KnatSurveyManager(self.db, gate, equipment=eq, supplies=sup, survival=surv, clock=self.clock)
        mapper = WorldMapper(self.db, gate, clock=self.clock)
        combat = CombatEngine(self.db, gate, surv, None, clock=self.clock)
        planner = TaskPlanner(self.db, surv, combat, skills, eq, supplies=sup, knat_survey=knat, mapper=mapper)

        # 1. Training with no trainer sets skill training backoff
        p1 = planner.plan_next_task(self.db.get_character_state())
        self.assertEqual(p1.task_type, "training")
        asyncio.run(skills.train_unlocked_skills(mapper=mapper))
        self.assertTrue(skills.is_skill_training_backed_off())

        # 2. Supplies restock with unreachable shop sets restock backoff
        p2 = planner.plan_next_task(self.db.get_character_state())
        self.assertEqual(p2.task_type, "supplies_restock")
        asyncio.run(sup.restock_supplies(mapper=mapper))
        self.assertTrue(sup.is_restock_backed_off())

        # 3. Unreachable knat_service must NOT spin in planner (either suppressed by path check or backed off after failure)
        res_k = asyncio.run(knat.visit_knat_service("blacksmith", mapper=mapper))
        self.assertFalse(res_k["ok"])
        self.assertIsNone(knat.needs_hub_service(self.db.get_character_state()))

        # Planner now falls cleanly past training/supplies_restock/knat_service
        p3 = planner.plan_next_task(self.db.get_character_state())
        self.assertNotIn(p3.task_type, ("training", "supplies_restock", "survey"))

    def test_orchestrator_no_task_recovery_with_data_gate_stale_target_blocked_and_backoff(self) -> None:
        r_knat = self.db.upsert_room(100, "Town Square", "Knat", visited=True)
        self.db.update_character_vitals(
            char_name="Dorn", class_name="Warrior", level=2, hp_cur=40, hp_max=40,
            mv_cur=100, mv_max=100, practice_points=0,
            room_key=r_knat, room_vnum=100, room_area="Knat",
        )
        self.db.set_kv("bootstrap_done", True)

        sent: list[str] = []

        async def transport(cmd: str) -> list[str]:
            sent.append(cmd)
            if cmd == "look":
                return ["Town Square", "[Exits: ]"]
            return ["Ok."]

        gate = CommandGate(self.db, transport, clock=self.clock)
        surv = SurvivalPlanner(self.db, gate, clock=self.clock)
        skills = SkillsManager(self.db, gate, surv)
        cat = CatalogueManager(self.db, gate, surv, clock=self.clock)
        eq = EquipmentManager(self.db, gate, surv, catalogue=cat, clock=self.clock)
        mapper = WorldMapper(self.db, gate, clock=self.clock)
        combat = CombatEngine(self.db, gate, surv, cat, clock=self.clock)
        sup_lessons = LessonFixEngine(self.db, gate, clock=self.clock, fixes_report_path=str(self.tmp_dir / "fix.txt"))
        supervisor = ActivePlaySupervisor(self.db, gate, survival=surv, mapper=mapper, lesson_engine=sup_lessons, clock=self.clock)
        planner = TaskPlanner(self.db, surv, combat, skills, eq, mapper=mapper, catalogue=cat, supervisor=supervisor)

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
            supervisor=supervisor,
            clock=self.clock,
            loop_tick_sec=0.05,
        )
        orch.start("#botstart")

        # (A) Even with data_gate_reason on explore returning 0 steps, _run_no_task_recovery MUST run!
        rec_called: list[tuple[str, ...]] = []
        orig_rec = orch._run_no_task_recovery

        async def spy_rec(*, exclude: tuple[str, ...] = ()) -> str:
            rec_called.append(exclude)
            return await orig_rec(exclude=exclude)

        orch._run_no_task_recovery = spy_rec  # type: ignore[method-assign]
        res1 = asyncio.run(orch.step_once())
        self.assertEqual(len(rec_called), 1)
        self.assertEqual(res1["outcome"].get("steps"), 0)

        # (B) run_combat_step returning "no_action_available" must clear stale active_hunt_target
        self.db.set_kv("active_hunt_target", "a ghost mob")
        self.db.set_kv("active_hunt_keyword", "ghost")

        async def fake_combat_step(*_a: Any, **_kw: Any) -> dict[str, Any]:
            return {"action": None, "outcome": "no_action_available"}

        combat.run_combat_step = fake_combat_step  # type: ignore[method-assign]
        res_hunt = asyncio.run(orch.step_once())
        self.assertEqual(res_hunt["task"], "hunting")
        self.assertIsNone(self.db.get_kv("active_hunt_target"))
        self.assertIsNone(self.db.get_kv("active_hunt_keyword"))

        # (C) BLOCKED mode must NOT be overwritten back to ACTIVE without changing strategy/area
        supervisor.ladder_level = 4
        asyncio.run(supervisor.run_course_correction_ladder(self.db.get_character_state(), trigger_reason="test_block"))
        self.assertEqual(supervisor.mode, "BLOCKED")
        res_blk = asyncio.run(orch.step_once())
        self.assertEqual(supervisor.mode, "BLOCKED")
        self.assertEqual(res_blk["task"], "BLOCKED")

        # Changing area (e.g. moving to Hobgoblin Keep) unlocks BLOCKED -> ACTIVE
        r_other = self.db.upsert_room(200, "Keep Gate", "Hobgoblin Keep", visited=True)
        self.db.update_character_vitals(room_key=r_other, room_vnum=200, room_area="Hobgoblin Keep")
        asyncio.run(orch.step_once())
        self.assertEqual(supervisor.mode, "ACTIVE")

        # (D) Zero-command / zero-progress tick in run_loop enforces sleep >= 1.0s
        sleep_timeouts: list[float] = []

        async def fake_zero_step() -> dict[str, Any]:
            return {"executed": True, "task": "travel", "outcome": {"steps": 0}}

        orch.step_once = fake_zero_step  # type: ignore[method-assign]
        orig_wait_for = asyncio.wait_for

        async def spy_wait_for(coro: Any, timeout: Optional[float] = None) -> Any:
            if timeout is not None:
                sleep_timeouts.append(float(timeout))
            orch.stop("test_stop_after_one_tick")
            return await orig_wait_for(coro, timeout=0.01)

        asyncio.wait_for = spy_wait_for  # type: ignore[assignment]
        try:
            asyncio.run(orch.run_loop())
        finally:
            asyncio.wait_for = orig_wait_for  # type: ignore[assignment]

        self.assertTrue(sleep_timeouts)
        self.assertGreaterEqual(sleep_timeouts[0], 1.0)

    def test_supervisor_ping_pong_two_rooms_does_not_reset_stall_timer(self) -> None:
        r_a = self.db.upsert_room(100, "Room A", "Knat", visited=True)
        r_b = self.db.upsert_room(101, "Room B", "Knat", visited=True)
        self.db.update_character_vitals(
            char_name="Dorn", class_name="Warrior", level=5, hp_cur=100, hp_max=100,
            mv_cur=100, mv_max=100, room_key=r_a, room_vnum=100, room_area="Knat",
        )
        gate = CommandGate(self.db, lambda _c: asyncio.sleep(0, result=[]), clock=self.clock)
        sup = ActivePlaySupervisor(self.db, gate, clock=self.clock)

        # Initial baseline at room A
        sup.update_progress_meter(self.db.get_character_state())

        # Ping-pong A <-> B for 200 seconds (> 180s stall timeout) with zero XP/kills/items/rooms
        for step in range(10):
            self.clock.advance(20.0)
            nxt = r_b if step % 2 == 0 else r_a
            nxt_v = 101 if step % 2 == 0 else 100
            self.db.update_character_vitals(room_key=nxt, room_vnum=nxt_v)
            prog = sup.update_progress_meter(self.db.get_character_state())

        self.assertTrue(prog["stalled"])
        self.assertGreaterEqual(prog["time_since_last_progress"], 180.0)


if __name__ == "__main__":
    unittest.main()
