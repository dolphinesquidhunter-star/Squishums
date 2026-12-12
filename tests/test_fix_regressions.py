"""Targeted unit tests verifying the live-play bugfixes (Fixes 1-10)."""

from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
import unittest.mock
from pathlib import Path

from dod_bot_pkg.bosses import BossEngine
from dod_bot_pkg.combat import CombatEngine
from dod_bot_pkg.command_gate import CommandGate
from dod_bot_pkg.db import BotDatabase
from dod_bot_pkg.hunting import HuntingManager, derive_mob_keywords
from dod_bot_pkg.mapper import parse_exits_text
from dod_bot_pkg.parser import parse_exit_tokens
from dod_bot_pkg.survival import SurvivalPlanner


class FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.t = start

    def __call__(self) -> float:
        return self.t

    def advance(self, dt: float) -> float:
        self.t += dt
        return self.t


class TestExitsConsiderAndKeywords(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "test.db"
        self.db = BotDatabase(self.db_path)
        self.clock = FakeClock()

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def test_fix1_exits_comma_and_period_parsed(self) -> None:
        exits = parse_exits_text("north, east.")
        self.assertEqual([(e.direction, e.is_closed) for e in exits], [("north", False), ("east", False)])
        exits_closed = parse_exits_text("(north), east.")
        self.assertEqual(
            [(e.direction, e.is_closed) for e in exits_closed],
            [("north", True), ("east", False)],
        )
        toks = parse_exit_tokens("north, (south), east.")
        self.assertEqual(
            [(t.direction, t.is_closed) for t in toks],
            [("north", False), ("south", True), ("east", False)],
        )

    def test_fix2_easy_vs_strong_consider_and_unknown_blocked(self) -> None:
        tier_nm, _, far_nm, _ = BossEngine.evaluate_consider("A small rat is no match for you.")
        self.assertEqual(tier_nm, "easy")
        self.assertFalse(far_nm)

        tier_em, _, far_em, _ = BossEngine.evaluate_consider("A small rat is an easy match for you.")
        self.assertEqual(tier_em, "easy")
        self.assertFalse(far_em)

        tier_ynm, _, far_ynm, _ = BossEngine.evaluate_consider("You are no match for the iron golem.")
        self.assertEqual(tier_ynm, "far_stronger")
        self.assertTrue(far_ynm)

        tier_fort, _, far_fort, _ = BossEngine.evaluate_consider("He is built like a fortress.")
        self.assertEqual(tier_fort, "far_stronger")
        self.assertTrue(far_fort)

        gate = CommandGate(self.db, lambda cmd: asyncio.sleep(0, result=[]), clock=self.clock)
        surv = SurvivalPlanner(self.db, gate, clock=self.clock)
        bosses = BossEngine(self.db, gate, surv, clock=self.clock)
        hunting = HuntingManager(self.db, gate, bosses=bosses)

        self.assertFalse(hunting._consider_marks_far_stronger("A small rat is no match for you.", 3))
        self.assertFalse(hunting._consider_marks_far_stronger("A small rat is an easy match.", 3))
        self.assertTrue(hunting._consider_marks_far_stronger("You are no match for him.", 3))
        self.assertTrue(hunting._consider_marks_far_stronger("He is built like a fortress.", 3))
        # Unreadable / unknown consider without level must be blocked
        self.assertTrue(hunting._consider_marks_far_stronger("Zzzglorp wibbles strangely.", 3))

    def test_fix3_keyword_from_presence_and_subject_validation(self) -> None:
        kws = derive_mob_keywords("A small rat is here.")
        self.assertEqual(kws[0], "rat")
        self.assertNotIn("here", kws)
        self.assertEqual(CombatEngine._keyword_from_mob("A small rat is here."), "rat")

        rk = self.db.upsert_room(100, "Alley", "Midgaard", visited=True)
        self.db.conn.execute("UPDATE rooms SET mobs_seen_json = ? WHERE room_key = ?", ('["A small rat is here."]', rk))
        self.db.conn.commit()
        self.db.update_character_vitals(level=3, room_vnum=100, room_key=rk, room_title="Alley", room_area="Midgaard")

        sent: list[str] = []

        async def transport(cmd: str) -> list[str]:
            sent.append(cmd)
            if cmd == "consider rat":
                # Wrong subject in room -> should reject and try next keyword ('small')
                return ["The town beggar is no match for you."]
            if cmd == "consider small":
                return ["A small rat is an easy match."]
            return []

        gate = CommandGate(self.db, transport, clock=self.clock)
        surv = SurvivalPlanner(self.db, gate, clock=self.clock)
        bosses = BossEngine(self.db, gate, surv, clock=self.clock)
        combat = CombatEngine(self.db, gate, surv, bosses=bosses, clock=self.clock)
        hunting = HuntingManager(self.db, gate, bosses=bosses, combat=combat)

        pick = asyncio.run(hunting.pick_target(self.db.get_character_state()))
        self.assertTrue(pick["found"])
        self.assertEqual(pick["keyword"], "small")
        self.assertEqual(sent, ["consider rat", "consider small"])


class TestSpinLoopsAndCrawlerGuards(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = BotDatabase(Path(self.tmp.name) / "test.db")
        self.clock = FakeClock()

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def test_fix4a_data_gate_logs_only_on_reason_change(self) -> None:
        from dod_bot_pkg.equipment import EquipmentManager

        gate = CommandGate(self.db, lambda _c: asyncio.sleep(0, result=[]), clock=self.clock)
        surv = SurvivalPlanner(self.db, gate, clock=self.clock)
        eq = EquipmentManager(self.db, gate, surv, clock=self.clock)
        with self.assertLogs("dod_equipment", level="INFO") as cm:
            eq._record_data_gate_skip("gear_run", "skipped: no item data")
            eq._record_data_gate_skip("gear_run", "skipped: no item data")
            eq._record_data_gate_skip("gear_run", "skipped: no item data")
        self.assertEqual(len(cm.output), 1)
        with self.assertLogs("dod_equipment", level="INFO") as cm2:
            eq._record_data_gate_skip("gear_run", "skipped: different reason")
        self.assertEqual(len(cm2.output), 1)

    def test_fix4b_transmit_count_and_run_loop_exponential_backoff(self) -> None:
        from dod_bot_pkg.catalogue import CatalogueManager
        from dod_bot_pkg.equipment import EquipmentManager
        from dod_bot_pkg.mapper import WorldMapper
        from dod_bot_pkg.orchestrator import BotOrchestrator
        from dod_bot_pkg.planner import PlannedTask
        from dod_bot_pkg.skills import SkillsManager

        sent: list[str] = []

        async def transport(cmd: str) -> list[str]:
            sent.append(cmd)
            return ["Ok."]

        gate = CommandGate(self.db, transport, clock=self.clock)
        self.assertEqual(gate.transmit_count, 0)
        asyncio.run(gate.send("look"))
        self.assertEqual(gate.transmit_count, 1)

        class SilentPlanner:
            def plan_next_task(self, _st):
                return PlannedTask(task_type="survey", category="equipment", reason="noop")

        surv = SurvivalPlanner(self.db, gate, clock=self.clock)
        rk = self.db.upsert_room(100, "Square", "Midgaard", visited=True)
        self.db.update_character_vitals(
            char_name="Loriska", class_name="Cleric", level=3, hp_cur=50, hp_max=50,
            mv_cur=100, mv_max=100, room_key=rk, room_vnum=100, room_area="Midgaard",
        )
        self.db.set_kv("bootstrap_done", True)
        orch = BotOrchestrator(
            db=self.db,
            gate=gate,
            survival=surv,
            combat=CombatEngine(self.db, gate, surv, clock=self.clock),
            skills=SkillsManager(self.db, gate, surv),
            equipment=EquipmentManager(self.db, gate, surv, clock=self.clock),
            mapper=WorldMapper(self.db, gate, clock=self.clock),
            catalogue=CatalogueManager(self.db, gate, surv),
            planner=SilentPlanner(),
            clock=self.clock,
            loop_tick_sec=0.05,
        )

        recorded_sleeps: list[float] = []
        orig_wait_for = asyncio.wait_for

        async def fake_wait_for(coro, timeout=None):
            if timeout is not None:
                recorded_sleeps.append(float(timeout))
                try:
                    coro.close()
                except Exception:
                    pass
                if len(recorded_sleeps) >= 8:
                    orch.stop("test_done", kill_switch=True)
                raise asyncio.TimeoutError()
            return await orig_wait_for(coro, timeout=timeout)

        orch.start()
        with unittest.mock.patch("dod_bot_pkg.orchestrator.asyncio.wait_for", side_effect=fake_wait_for):
            asyncio.run(orch.run_loop())
        self.assertGreaterEqual(len(recorded_sleeps), 6)
        self.assertGreater(recorded_sleeps[1], recorded_sleeps[0])
        self.assertEqual(recorded_sleeps[-1], 5.0)

    def test_fix4c_unknown_hp_max_stops_with_alert_no_rest(self) -> None:
        from dod_bot_pkg.area_readiness import AreaReadinessManager
        from dod_bot_pkg.catalogue import CatalogueManager
        from dod_bot_pkg.equipment import EquipmentManager
        from dod_bot_pkg.mapper import WorldMapper
        from dod_bot_pkg.orchestrator import BotOrchestrator
        from dod_bot_pkg.planner import TaskPlanner
        from dod_bot_pkg.skills import SkillsManager

        sent: list[str] = []

        async def transport(cmd: str) -> list[str]:
            sent.append(cmd)
            return ["Ok."]

        gate = CommandGate(self.db, transport, clock=self.clock)
        surv = SurvivalPlanner(self.db, gate, clock=self.clock)
        skills = SkillsManager(self.db, gate, surv)
        eq = EquipmentManager(self.db, gate, surv, clock=self.clock)
        arm = AreaReadinessManager(self.db, equipment=eq, survival=surv)
        rk = self.db.upsert_room(100, "Square", "Midgaard", visited=True)
        self.db.update_character_vitals(
            char_name="Loriska", class_name="Cleric", level=3, hp_cur=15, hp_max=None,
            mv_cur=100, mv_max=None, room_key=rk, room_vnum=100, room_area="Midgaard",
        )
        self.db.insert_combat_log(
            mob_name="rat", room_key=rk, room_vnum=100, area="Midgaard",
            actions=["kill rat"], damage_dealt_events=1, damage_taken=20,
            resource_type="mana", resource_used=0, resource_gained=0,
            time_to_kill_sec=1.0, rounds=1, xp_gained=10, result="victory",
        )
        self.db.set_kv("bootstrap_done", True)
        res = arm.evaluate_resources_to_continue_leveling("Midgaard", "rat")
        self.assertFalse(res["continue"])
        self.assertEqual(res["recommended_action"], "alert_prompt_max_hp")

        planner = TaskPlanner(self.db, surv, CombatEngine(self.db, gate, surv, clock=self.clock), skills, eq, area_readiness=arm)
        orch = BotOrchestrator(
            db=self.db,
            gate=gate,
            survival=surv,
            combat=CombatEngine(self.db, gate, surv, clock=self.clock),
            skills=skills,
            equipment=eq,
            mapper=WorldMapper(self.db, gate, clock=self.clock),
            catalogue=CatalogueManager(self.db, gate, surv),
            planner=planner,
            clock=self.clock,
        )
        orch.start()
        out = asyncio.run(orch.step_once())
        self.assertEqual(out["task"], "STOPPED")
        self.assertEqual(out["reason"], "hp_max_unknown")
        self.assertIn("max HP", orch.panel_alert)
        self.assertNotIn("rest", sent)

    def test_fix4d_crawler_own_class_only_and_stops_slist_after_two_failures(self) -> None:
        from dod_bot_pkg.crawler import MasterCrawler

        self.db.update_character_vitals(char_name="Loriska", class_name="Cleric", level=3)
        sent: list[str] = []

        async def transport(cmd: str) -> list[str]:
            sent.append(cmd)
            if cmd == "slist Cleric":
                return []
            if cmd.startswith("slist "):
                return ["You cannot view another class's skill list."]
            if cmd == "commands":
                return ["look score"]
            if cmd == "help class":
                return ["0 Cleric", "1 Mage"]
            if cmd == "hlist 0 100":
                return ["0 LOOK"]
            return [f"Help for {cmd}"]

        gate = CommandGate(self.db, transport, clock=self.clock)
        crawler = MasterCrawler(self.db, gate, is_stopped=lambda: False)
        for _ in range(5):
            res = asyncio.run(crawler.crawl_remaining_step(max_items=50))
            if res["done"] or res["advanced"] == 0:
                break
        self.assertLessEqual(sent.count("slist Cleric"), 2)
        self.assertIn("help Cleric", sent)
        self.assertNotIn("help Mage", sent)
        self.assertNotIn("help Warrior", sent)


class TestCleanMobNamesNoDoubleKillAndHaltSignals(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "test.db"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_fix5_clean_mob_names_and_single_kill_row_when_streamed(self) -> None:
        from dod_bot_pkg.brain import BotBrain
        from dod_bot_pkg.config import BotConfig
        from dod_bot_pkg.quests import _mob_kw

        self.assertEqual(_mob_kw("A small rat is here."), "rat")

        cfg = BotConfig(db_path=str(self.db_path))
        brain = BotBrain(cfg)
        try:
            rk = brain.db.upsert_room(100, "Alley", "Midgaard", visited=True)
            brain.db.update_character_vitals(
                char_name="Loriska",
                class_name="Cleric",
                level=3,
                hp_cur=60,
                hp_max=60,
                mv_cur=100,
                mv_max=100,
                room_vnum=100,
                room_key=rk,
                room_title="Alley",
                room_area="Midgaard",
            )
            brain.db.upsert_mob("A small rat is here.")
            brain.db.record_mob_spawn("A small rat is here.", rk, 100, "Midgaard")
            mob_names = [r["name"] for r in brain.db.conn.execute("SELECT name FROM mobs").fetchall()]
            self.assertEqual(mob_names, ["A small rat"])
            spawn_names = [r["mob_name"] for r in brain.db.conn.execute("SELECT mob_name FROM mob_spawns").fetchall()]
            self.assertEqual(spawn_names, ["A small rat"])

            from dod_bot_pkg.brain import _PendingCapture
            from dod_bot_pkg.login import LoginState

            brain.login.state = LoginState.LOGGED_IN
            brain.kill_switch_active = False
            brain.orchestrator.start()

            async def run_flow() -> None:
                async def fake_transport(cmd: str) -> list[str]:
                    cap = _PendingCapture(command=cmd)
                    brain._pending_capture = cap
                    lines = [
                        "Your crush hits A small rat!",
                        "A small rat is DEAD!!",
                        "You receive 45 experience points.",
                    ]
                    try:
                        for l in lines:
                            brain.on_incoming_line(l, l, False)
                        brain.on_incoming_line("<60/60hp 50/50m 100mv #100> ", "<60/60hp 50/50m 100mv #100> ", True)
                        return list(cap.lines)
                    finally:
                        if brain._pending_capture is cap:
                            brain._pending_capture = None

                from dod_bot_pkg.combat import CombatActionSpec

                brain.gate._transport_send = fake_transport
                res = await brain.combat.run_combat_step(
                    "rat",
                    [CombatActionSpec("kill {target}", "combat:kill")],
                )
                self.assertEqual(res["outcome"], "ok")

            asyncio.run(run_flow())
            kh_cnt = brain.db.conn.execute("SELECT COUNT(*) FROM kill_history").fetchone()[0]
            cl_cnt = brain.db.conn.execute("SELECT COUNT(*) FROM combat_logs").fetchone()[0]
            me_cnt = brain.db.conn.execute("SELECT COUNT(*) FROM mob_encounters").fetchone()[0]
            self.assertEqual(kh_cnt, 1)
            self.assertEqual(cl_cnt, 1)
            self.assertEqual(me_cnt, 1)
        finally:
            brain.db.close()

    def test_fix6_tell_from_zeus_and_death_halt_bot_immediately(self) -> None:
        from dod_bot_pkg.brain import BotBrain
        from dod_bot_pkg.config import BotConfig

        cfg = BotConfig(db_path=str(self.db_path))
        brain = BotBrain(cfg)
        try:
            self.assertFalse(brain.should_answer_public_chat("tell", "Zeus"))
            sent: list[str] = []

            async def fake_transport(cmd: str) -> list[str]:
                sent.append(cmd)
                return ["Ok."]

            brain.gate._transport_send = fake_transport
            brain.orchestrator.start()
            brain.on_incoming_line("Zeus tells you, 'Are you a bot?'", "Zeus tells you, 'Are you a bot?'")
            self.assertTrue(brain.kill_switch_active)
            self.assertIn("MESSAGE from Zeus: bot stopped", brain.panel_alert)
            self.assertFalse(brain.orchestrator.running)
            with self.assertRaises(Exception):
                asyncio.run(brain.gate.send("look"))
            self.assertEqual(sent, [])
        finally:
            brain.db.close()

        brain2 = BotBrain(BotConfig(db_path=str(Path(self.tmp.name) / "test2.db")))
        try:
            from dod_bot_pkg.login import LoginState

            brain2.login.state = LoginState.LOGGED_IN
            brain2.orchestrator.start()
            brain2.combat.feed_line("A fierce dragon hits you!")
            brain2.on_incoming_line("You have been KILLED!!", "You have been KILLED!!")
            self.assertTrue(brain2.kill_switch_active)
            self.assertIn("PLAYER KILLED", brain2.panel_alert)
            self.assertIsNotNone(brain2.db.get_kv("corpse_recovery"))
        finally:
            brain2.db.close()

    def test_fix7_score_reads_class_without_profile_seeding_and_halts_if_unreadable(self) -> None:
        from dod_bot_pkg.brain import BotBrain
        from dod_bot_pkg.command_gate import CommandGate
        from dod_bot_pkg.config import BotConfig
        from dod_bot_pkg.login import LoginState

        prof_path = Path(self.tmp.name) / "profiles.json"
        prof_path.write_text(
            json.dumps(
                {
                    "active_character": "loriska",
                    "credentials_file": "missing.json",
                    "profiles": {
                        "loriska": {"name": "Loriska", "race": "Human", "class_name": "Warrior"}
                    },
                }
            ),
            encoding="utf-8",
        )
        cfg = BotConfig(
            db_path=str(self.db_path),
            profiles_path=str(prof_path),
            non_combat_min_delay=0.0,
            non_combat_max_delay=0.0,
        )
        brain = BotBrain(cfg)
        try:
            # Must NOT seed class_name from profile
            self.assertIsNone(brain.db.get_character_state().get("class_name"))

            # If score reply lacks class/level during startup -> halt_with_alert
            async def bad_score_transport(cmd: str) -> list[str]:
                if cmd == "score":
                    return ["You feel fine."]
                return ["Ok."]

            brain.gate = CommandGate(brain.db, bad_score_transport, is_stopped=lambda: brain.kill_switch_active)
            brain.supplies.gate = brain.gate
            brain.prompt_manager.gate = brain.gate
            brain.mapper.gate = brain.gate
            brain.combat.gate = brain.gate
            brain.login.state = LoginState.LOGGED_IN
            brain.kill_switch_active = False

            asyncio.run(brain._startup_sequence())
            self.assertTrue(brain.kill_switch_active)
            self.assertIn("unreadable", brain.panel_alert.lower())
        finally:
            brain.db.close()

        # Verify parse_score_stats handles Level, Class, Total Copper on clean DB
        brain_ok = BotBrain(BotConfig(db_path=str(Path(self.tmp.name) / "ok_score.db"), profiles_path=str(prof_path)))
        try:
            parsed = brain_ok.supplies.parse_score_stats(
                [
                    "Name : Loriska   Class : Cleric   Race : Human",
                    "Level : 3       Total Copper : 1,250",
                    "Hitpoints : 34 of 34   Mana : 112 of 112   Move : 100 of 100",
                ]
            )
            self.assertEqual(parsed["class_name"], "Cleric")
            self.assertEqual(parsed["level"], 3)
            self.assertEqual(parsed["total_copper"], 1250)
        finally:
            brain_ok.db.close()

    def test_fix8_looks_like_prompt_ignores_percent_and_startup_order_gates_crawl(self) -> None:
        from dod_bot_pkg.brain import BotBrain
        from dod_bot_pkg.command_gate import CommandGate
        from dod_bot_pkg.config import BotConfig
        from dod_bot_pkg.login import LoginState
        from dod_bot_pkg.parser import looks_like_prompt

        self.assertFalse(looks_like_prompt("[%h/%Hhp %m/%Mm %v/%Vmv] >"))
        self.assertFalse(looks_like_prompt("<%hhp %mm %vmv>"))
        self.assertTrue(looks_like_prompt("[26/26hp 120/120m 100/100mv] >"))

        cfg = BotConfig(
            db_path=str(self.db_path),
            profiles_path=str(Path(self.tmp.name) / "missing_profiles.json"),
            non_combat_min_delay=0.0,
            non_combat_max_delay=0.0,
        )
        brain = BotBrain(cfg)
        try:
            sent_cmds: list[str] = []

            async def startup_transport(cmd: str) -> list[str]:
                sent_cmds.append(cmd)
                low = cmd.strip().lower()
                if low == "score":
                    return [
                        "Name : Loriska   Class : Cleric   Race : Human",
                        "Level : 3       Alignment : Good (350)",
                        "Hitpoints : 34 of 34   Mana : 112 of 112   Move : 100 of 100",
                    ]
                if low == "equipment":
                    return ["You are using:", "<wielded> a wooden mace"]
                if low == "inventory":
                    return ["Nothing."]
                if low == "look":
                    return ["Temple Square", "A marble plaza.", "Exits: north."]
                if low == "help cleric":
                    return ["Cleric spells and abilities."]
                if low == "areas":
                    return ["Author | Area | Avg | Recommended |", "Minex | Temple of Knat | 3 | 1 - 5 |"]
                if low in ("affects", "affected"):
                    return ["No affects."]
                return ["Ok."]

            brain.gate = CommandGate(brain.db, startup_transport, is_stopped=lambda: brain.kill_switch_active)
            brain.supplies.gate = brain.gate
            brain.equipment.gate = brain.gate
            brain.prompt_manager.gate = brain.gate
            brain.mapper.gate = brain.gate
            brain.combat.gate = brain.gate
            brain.crawler.gate = brain.gate
            brain.orchestrator.gate = brain.gate
            brain.db.update_character_vitals(prompt_verified=1)

            async def fake_apply_cfg():
                return []

            brain.prompt_manager.apply_verified_bot_config = fake_apply_cfg  # type: ignore[method-assign]
            brain.orchestrator.run_loop = lambda: asyncio.sleep(0)  # type: ignore[method-assign]
            brain.orchestrator.start_background_tasks = lambda: None  # type: ignore[method-assign]
            brain.login.state = LoginState.LOGGED_IN
            brain.kill_switch_active = False

            asyncio.run(brain._startup_sequence())
            self.assertEqual(sent_cmds[0], "score")
            self.assertIn("look", sent_cmds)
            self.assertEqual(sent_cmds.count("help Cleric"), 1)
            self.assertEqual(sent_cmds.count("areas"), 1)
            # Must NOT crawl hlist or other classes during startup
            self.assertFalse(any(c.startswith("hlist") or c.startswith("slist") for c in sent_cmds), sent_cmds)
            self.assertTrue(brain.db.has_command_capture("help Cleric"))
            self.assertTrue(brain.db.has_command_capture("areas"))

            # Crawl must NOT run in orchestrator when <10 kills or not full HP
            crawl_ran = 0

            async def track_crawl(*_a, **_kw):
                nonlocal crawl_ran
                crawl_ran += 1
                return {"advanced": 1}

            brain.crawler.has_pending_background_crawl = lambda: True  # type: ignore[method-assign]
            brain.crawler.crawl_remaining_step = track_crawl  # type: ignore[method-assign]
            brain.orchestrator.start("#botstart")
            asyncio.run(brain.orchestrator.step_once())
            self.assertEqual(crawl_ran, 0)
        finally:
            brain.db.close()

    def test_fix9_hunger_thirst_variants_empty_inv_and_hazard_water_exclusions(self) -> None:
        from dod_bot_pkg.brain import BotBrain
        from dod_bot_pkg.command_gate import CommandGate
        from dod_bot_pkg.config import BotConfig
        from dod_bot_pkg.login import LoginState
        from dod_bot_pkg.parser import StreamParser
        from dod_bot_pkg.survival import SurvivalPlanner

        parser = StreamParser()
        h1 = parser.feed_line("You are STARVING!")
        h2 = parser.feed_line("You are famished.")
        t1 = parser.feed_line("You are DYING of THIRST!")
        t2 = parser.feed_line("Your mouth is parched.")
        self.assertEqual(h1[0].kind, "hunger")
        self.assertEqual(h1[0].data["severity"], 3)
        self.assertEqual(h2[0].kind, "hunger")
        self.assertEqual(t1[0].kind, "thirst")
        self.assertEqual(t1[0].data["severity"], 3)
        self.assertEqual(t2[0].kind, "thirst")

        cfg = BotConfig(
            db_path=str(self.db_path),
            profiles_path=str(Path(self.tmp.name) / "missing_profiles.json"),
            non_combat_min_delay=0.0,
            non_combat_max_delay=0.0,
        )
        brain = BotBrain(cfg)
        try:
            # Empty inventory "Nothing." must not become item "nothing"
            snap = brain.equipment.parse_inventory_output(["You are carrying:", "  Nothing."])
            self.assertEqual(snap.carrying_count, 0)
            self.assertEqual(snap.items, [])

            # Water keywords + hazardous liquid exclusion
            surv = SurvivalPlanner(brain.db, brain.gate)
            self.assertEqual(surv._find_fountain_keyword_in_room(["An old village well stands here."]), "well")
            self.assertEqual(surv._find_fountain_keyword_in_room(["A clear spring bubbles up from the rocks."]), "spring")
            self.assertEqual(surv._find_fountain_keyword_in_room(["A crystal stream winds east."]), "stream")
            self.assertIsNone(surv._find_fountain_keyword_in_room(["A fountain of boiling blood bubbles here."]))
            self.assertIsNone(surv._find_fountain_keyword_in_room(["A bubbling pool of green acid lies here."]))

            # Unsatisfied hunger/thirst backs off without stopping and advances to next goal
            async def empty_transport(cmd: str) -> list[str]:
                if cmd == "inventory":
                    return ["You are carrying:", "  Nothing."]
                return ["Ok."]

            brain.gate = CommandGate(brain.db, empty_transport, is_stopped=lambda: brain.kill_switch_active)
            brain.survival.gate = brain.gate
            brain.combat.gate = brain.gate
            brain.orchestrator.gate = brain.gate
            brain.db.upsert_room(100, "Empty Cavern", "Dark Cave", visited=True)
            brain.db.set_kv("starter_bootstrap_done", True)
            brain.db.set_kv("kill_switch_active", False)
            brain.db.update_character_vitals(
                char_name="Loriska",
                class_name="Cleric",
                level=3,
                hp_cur=34,
                hp_max=34,
                room_vnum=100,
                room_title="Empty Cavern",
                room_area="Dark Cave",
                room_key="100::Empty Cavern::Dark Cave",
                prompt_verified=1,
            )
            brain.login.state = LoginState.LOGGED_IN
            brain.kill_switch_active = False
            brain.orchestrator.kill_switch_active = False
            brain.combat.hunger_pending = True
            brain.orchestrator.start("#botstart")
            step_res = asyncio.run(brain.orchestrator.step_once())
            self.assertNotEqual(step_res.get("task"), "STOPPED")
            self.assertFalse(brain.orchestrator.is_stopped())
            self.assertTrue(brain.gate.is_on_cooldown("survival:hunger_backoff"))
            next_plan = brain.orchestrator.planner.plan_next_task(brain.db.get_character_state())
            self.assertNotEqual(next_plan.task_type, "hunger")

            # Same for thirst: backs off and does NOT stop the bot
            brain.combat.thirst_pending = True
            brain.orchestrator.start("#botstart")
            brain.gate.record_failure("satisfy_hunger", "no_viable_food_source", cooldown_key="survival:hunger_backoff")
            step_res2 = asyncio.run(brain.orchestrator.step_once())
            self.assertNotEqual(step_res2.get("task"), "STOPPED")
            self.assertFalse(brain.orchestrator.is_stopped())
            self.assertTrue(brain.gate.is_on_cooldown("survival:thirst_backoff"))

            # Satiety message clears pending & backoff
            brain.on_incoming_line("You are too full to eat more.", "You are too full to eat more.")
            self.assertFalse(brain.combat.hunger_pending)
            self.assertFalse(brain.gate.is_on_cooldown("survival:hunger_backoff"))
        finally:
            brain.db.close()

    def test_fix10_combat_safety_flee_avoid_disarm_stun_safe_room_dreams_and_pager(self) -> None:
        from dod_bot_pkg.bosses import BossEngine
        from dod_bot_pkg.combat import CombatActionSpec, CombatConfig, CombatEngine
        from dod_bot_pkg.command_gate import CommandGate
        from dod_bot_pkg.db import BotDatabase
        from dod_bot_pkg.hunting import HuntingManager
        from dod_bot_pkg.parser import PAGER_PROMPT_RE
        from dod_bot_pkg.survival import SurvivalPlanner

        # Pager prompt standalone (C)ontinue
        self.assertIsNotNone(PAGER_PROMPT_RE.search("[Press Enter to continue]"))
        self.assertIsNotNone(PAGER_PROMPT_RE.search("(C)ontinue"))
        self.assertIsNotNone(PAGER_PROMPT_RE.search("(C)ontinue, (Q)uit"))

        # CartoBot two-part Experience + Strength consider scoring
        tier_easy, _, far_easy, _ = BossEngine.evaluate_consider(
            "A cellar rat is no match for you, and looks weak."
        )
        self.assertIn(tier_easy, ("trivial", "easy"))
        self.assertFalse(far_easy)

        tier_fort, _, far_fort, _ = BossEngine.evaluate_consider(
            "Gorak looks about as experienced as you, and is built like a fortress."
        )
        self.assertEqual(tier_fort, "far_stronger")
        self.assertTrue(far_fort)

        tier_hard, _, far_hard, _ = BossEngine.evaluate_consider(
            "The warlord is much more experienced than you, and looks stronger than you."
        )
        self.assertEqual(tier_hard, "far_stronger")
        self.assertTrue(far_hard)

        db = BotDatabase(self.db_path)
        try:
            r_town = db.upsert_room(1716, "Temple Square", "Midgaard", visited=True)
            r_wild = db.upsert_room(1717, "Forest Trail", "Haon Dor", visited=True)
            db.upsert_room_exit(r_town, "north", to_room_key=r_wild, to_vnum=1717, verified=True)
            db.upsert_room_exit(r_wild, "south", to_room_key=r_town, to_vnum=1716, verified=True)
            db.update_character_vitals(
                char_name="Loriska",
                class_name="Cleric",
                level=3,
                hp_cur=34,
                hp_max=34,
                resource_type="m",
                resource_cur=112,
                resource_max=112,
                room_vnum=1716,
                room_title="Temple Square",
                room_area="Midgaard",
                room_key=r_town,
            )
            db.upsert_equipped_gear(
                slot="wielded",
                item_key="wooden_mace",
                item_name="a wooden mace",
                keyword="mace",
                score=10.0,
            )

            sent: list[str] = []
            dreams_once = False

            async def transport(cmd: str) -> list[str]:
                nonlocal dreams_once
                sent.append(cmd)
                if cmd == "kill keeper":
                    return ["A magical force prevents you from attacking here."]
                if cmd == "kill ghost":
                    return ["They aren't here."]
                if cmd == "kill wolf":
                    if not dreams_once:
                        dreams_once = True
                        return ["In your dreams, or what?"]
                    return ["Your pound hits a timber wolf.", "<30/34hp 112/112m 100/100mv Room: <#1717> ] >"]
                if cmd in ("wake", "stand"):
                    return ["You wake and stand up."]
                if cmd in ("get mace", "wield mace"):
                    return ["Ok."]
                if cmd == "flee":
                    return ["You flee from combat! You lose 10 experience points."]
                return ["Ok."]

            clock = FakeClock()
            gate = CommandGate(db, transport, clock=clock)
            surv = SurvivalPlanner(db, gate, clock=clock)
            combat = CombatEngine(db, gate, surv, clock=clock)
            hunting = HuntingManager(db, gate, combat=combat)

            # Default flee threshold is 0.40 & excluded roles include postmaster/banker/guard/healer
            self.assertAlmostEqual(CombatConfig().flee_hp_pct, 0.40)
            for npc in ("The postmaster", "The city banker", "A city guard", "The temple healer"):
                excl, _ = hunting.is_excluded_mob(npc, db.get_character_state(), room_key=r_wild)
                self.assertTrue(excl, f"{npc} should be excluded")

            # 1) Safe room refusal -> flags no_combat_room (without dangerous=1) & clears target
            res_safe = asyncio.run(combat.run_combat_step("keeper", [CombatActionSpec("kill {target}", "kill")], mob_name="keeper"))
            self.assertEqual(res_safe["outcome"], "safe_room_blocked")
            self.assertTrue(db.is_room_no_combat(r_town))
            self.assertEqual(db.get_room(r_town)["dangerous"], 0)

            # 2) Move to wild room, missing target removes mob from room
            db.conn.execute(
                "UPDATE rooms SET mobs_seen_json = ? WHERE room_key = ?",
                (json.dumps(["A ghost is here.", "A timber wolf is here."]), r_wild),
            )
            db.conn.commit()
            db.update_character_vitals(room_vnum=1717, room_title="Forest Trail", room_area="Haon Dor", room_key=r_wild)
            res_miss = asyncio.run(combat.run_combat_step("ghost", [CombatActionSpec("kill {target}", "kill")], mob_name="A ghost"))
            self.assertEqual(res_miss["outcome"], "target_not_here")
            rem_mobs = json.loads(db.get_room(r_wild)["mobs_seen_json"])
            self.assertEqual(rem_mobs, ["A timber wolf is here."])

            # 3) "In your dreams" -> wake -> stand -> retries kill wolf immediately
            res_wake = asyncio.run(combat.run_combat_step("wolf", [CombatActionSpec("kill {target}", "kill")], mob_name="A timber wolf"))
            self.assertEqual(res_wake["outcome"], "ok")
            self.assertIn("wake", sent)
            self.assertIn("stand", sent)
            self.assertEqual(sent.count("kill wolf"), 2)

            # 4) Stun delays next combat step; disarm recovers weapon
            stun_evts = combat.feed_line("The wolf slams you, leaving you stunned!")
            self.assertTrue(any(e["kind"] == "stun" for e in stun_evts))
            lag_res = asyncio.run(combat.run_combat_step("wolf", [CombatActionSpec("kill {target}", "kill")], mob_name="A timber wolf"))
            self.assertEqual(lag_res["outcome"], "waiting_combat_lag")
            clock.advance(2.5)
            disarm_evts = combat.feed_line("The wolf DISARMS you and sends your wooden mace flying!")
            self.assertTrue(any(e["kind"] == "disarm" for e in disarm_evts))
            rearm_res = asyncio.run(combat.run_combat_step("wolf", [CombatActionSpec("kill {target}", "kill")], mob_name="A timber wolf"))
            self.assertEqual(rearm_res["outcome"], "rearmed")
            self.assertIn("get mace", sent)
            self.assertIn("wield mace", sent)

            # 5) >40% single-round burst triggers flee & fled mob is avoided until level-up
            combat.feed_line("The timber wolf mauls you!")
            combat.feed_line("[18/34hp 112/112m 100/100mv Room: <#1717> ] >")
            flee_now, why_flee = combat.should_flee()
            self.assertTrue(flee_now)
            self.assertIn("single_round_burst_over_40pct", str(why_flee))
            flee_res = asyncio.run(combat.run_combat_step("wolf", [CombatActionSpec("kill {target}", "kill")], mob_name="A timber wolf"))
            self.assertEqual(flee_res["outcome"], "fled")
            excl_fled, why_fled = hunting.is_excluded_mob("A timber wolf", db.get_character_state(), room_key=r_wild)
            self.assertTrue(excl_fled)
            self.assertEqual(why_fled, "fled_previously_wait_level_up")
            db.update_character_vitals(level=4)
            excl_lvl4, _ = hunting.is_excluded_mob("A timber wolf", db.get_character_state(), room_key=r_wild)
            self.assertFalse(excl_lvl4)

            # 6) 0 XP kill marks mob zero_xp_mob
            combat._ensure_fight("A tiny beetle", "beetle")
            combat.feed_line("A tiny beetle is DEAD!!")
            combat.feed_line("You receive 0 experience points.")
            excl_0xp, why_0xp = hunting.is_excluded_mob("A tiny beetle", db.get_character_state(), room_key=r_wild)
            self.assertTrue(excl_0xp)
            self.assertEqual(why_0xp, "zero_xp_mob")
        finally:
            db.close()

    def test_live_run_fixes_food_word_boundary_create_food_retry_command_gate_area_and_supervisor(self) -> None:
        from dod_bot_pkg.brain import BotBrain
        from dod_bot_pkg.command_gate import CommandGate
        from dod_bot_pkg.config import BotConfig
        from dod_bot_pkg.login import LoginState
        from dod_bot_pkg.mapper import WorldMapper, parse_where_area
        from dod_bot_pkg.parser import StreamParser
        from dod_bot_pkg.survival import SurvivalPlanner

        # 1) Parser accepts Room: <#1716> (with space after Room: as %R expands in DoD)
        parser = StreamParser()
        p_evts = parser.feed_line(
            "[BOT|41/41hp 129/129m 0/0bp 220/220mv 0 0/1000 day Room: <#1716> ] >",
            is_prompt_hint=True,
        )
        self.assertEqual(len(p_evts), 1)
        self.assertEqual(p_evts[0].data["room_vnum"], 1716)

        # 2) Area normalization: "area Hobgoblin Keep (By Minex/Tank)" -> "Hobgoblin Keep"
        where_area = parse_where_area(["Players near you in area Hobgoblin Keep (By Minex/Tank):"])
        self.assertEqual(where_area, "Hobgoblin Keep")

        cfg = BotConfig(
            db_path=str(self.db_path),
            profiles_path=str(Path(self.tmp.name) / "missing_profiles.json"),
            non_combat_min_delay=0.0,
            non_combat_max_delay=0.0,
        )
        brain = BotBrain(cfg)
        try:
            brain.db.upsert_area("Hobgoblin Keep", "Hobgoblin Keep", avg_mob_level=4, rec_min_level=2, rec_max_level=6)
            self.assertIsNotNone(brain.db.get_area("area Hobgoblin Keep (By Minex/Tank)"))
            self.assertIsNotNone(brain.area_readiness._get_area_row("area Hobgoblin Keep (By Minex/Tank)"))

            # 3) Word boundary prevents 'pear' matching 'appears'; create food retries concentration loss & eats 'fig'
            surv = SurvivalPlanner(brain.db, brain.gate)
            no_pear = surv.match_foods_in_lines(["a pomegranate suddenly appears."])
            self.assertFalse(any(m["eat_keyword"] == "pear" for m in no_pear))

            brain.db.upsert_skill("Cleric", "spell", 1, "create food", 75)
            brain.db.upsert_character_skill(
                char_name="Loriska", class_name="Cleric", skill_type="spell",
                skill_name="create food", unlocked_level=1, current_pct=75, adept_pct=75, category="survival",
            )
            brain.db.update_character_vitals(char_name="Loriska", class_name="Cleric", level=3, hp_cur=41, hp_max=41)
            sent_cf: list[str] = []
            cf_state = {"casts": 0, "got_fig": False}

            async def cf_transport(cmd: str) -> list[str]:
                sent_cf.append(cmd)
                if cmd == "inventory":
                    return ["You are carrying:", "  a fig"] if cf_state["got_fig"] else ["You are carrying:", "  Nothing."]
                if cmd == "cast 'create food'":
                    cf_state["casts"] += 1
                    if cf_state["casts"] == 1:
                        return ["You lost your concentration."]
                    return ["a fig suddenly appears."]
                if cmd == "look":
                    return ["A fig lies here."]
                if cmd == "get fig":
                    cf_state["got_fig"] = True
                    return ["You get a fig."]
                if cmd == "eat fig":
                    return ["You are too full to eat more."]
                return ["Ok."]

            gate_cf = CommandGate(brain.db, cf_transport)
            surv_cf = SurvivalPlanner(brain.db, gate_cf)
            res_cf = asyncio.run(surv_cf.satisfy_hunger(allow_remote_resupply=False))
            self.assertTrue(res_cf.satisfied)
            self.assertEqual(res_cf.source_used, "create_food")
            self.assertEqual(cf_state["casts"], 2)
            self.assertIn("eat fig", sent_cf)

            # 4) CommandGate catches Invalid Command... and standalone What?, and sync_affects remembers 'affected'
            self.assertEqual(CommandGate.match_failure_phrase(["Invalid Command..."]), "Invalid Command...")
            self.assertEqual(CommandGate.match_failure_phrase(["What?"]), "What?")
            self.assertIsNone(CommandGate.match_failure_phrase(["Someone asks: 'What? Are you sure?'"]))

            sent_aff: list[str] = []

            async def aff_transport(cmd: str) -> list[str]:
                sent_aff.append(cmd)
                if cmd == "affects":
                    return ["Huh?"]
                if cmd == "affected":
                    return ["You are affected by:", "Spell: 'armor' modifies armor class by -20 for 20 hours."]
                return ["Ok."]

            brain.combat.gate = CommandGate(brain.db, aff_transport)
            sync1 = asyncio.run(brain.combat.sync_affects(force=True))
            sync2 = asyncio.run(brain.combat.sync_affects(force=True))
            self.assertTrue(sync1["synced"])
            self.assertTrue(sync2["synced"])
            self.assertEqual(sent_aff, ["affects", "affected", "affected"])

            # 5) _scan_hidden_content caches room + invalid cmds and never logs error text as secret_discoveries
            sent_hid: list[str] = []

            async def hid_transport(cmd: str) -> list[str]:
                sent_hid.append(cmd)
                if cmd == "search":
                    return ["Invalid Command..."]
                if cmd == "detect traps":
                    return ["What?"]
                if cmd == "examine wall":
                    return ["You do not see that here."]
                return ["Ok."]

            brain.db.upsert_help_topic("SEARCH", 1, ["SEARCH"], "SEARCH", "Syntax: search", "Syntax: search")
            brain.db.upsert_help_topic("EXAMINE", 1, ["EXAMINE"], "EXAMINE", "Syntax: examine", "Syntax: examine")
            brain.db.upsert_skill("Cleric", "spell", 1, "detect traps", 75)
            brain.db.upsert_character_skill(
                char_name="Loriska", class_name="Cleric", skill_type="spell",
                skill_name="detect traps", unlocked_level=1, current_pct=75, adept_pct=75, category="utility",
            )
            mapper = WorldMapper(brain.db, CommandGate(brain.db, hid_transport))
            asyncio.run(mapper._scan_hidden_content("1716::Room::Area", "A stone wall stands here."))
            asyncio.run(mapper._scan_hidden_content("1716::Room::Area", "A stone wall stands here."))
            asyncio.run(mapper._scan_hidden_content("1717::Room2::Area", "Another wall stands here."))
            self.assertEqual(sent_hid.count("search"), 1)
            self.assertEqual(sent_hid.count("detect traps"), 1)
            secrets_cnt = brain.db.conn.execute("SELECT COUNT(*) AS c FROM secret_discoveries").fetchone()["c"]
            self.assertEqual(secrets_cnt, 0)

            # 6) #botstart resets supervisor progress timer so stall does not trigger right after idle disconnect
            brain.login.state = LoginState.LOGGED_IN
            brain.supervisor._last_progress_ts = 0.0
            brain.supervisor.ladder_level = 3
            brain.supervisor.mode = "BLOCKED"
            brain.orchestrator.start("#botstart")
            self.assertEqual(brain.supervisor.ladder_level, 0)
            self.assertEqual(brain.supervisor.mode, "ACTIVE")
            self.assertGreater(brain.supervisor._last_progress_ts, 0.0)

            # 7) help text mentioning hunger does not trigger hunger_pending
            from dod_bot_pkg.brain import _PendingCapture

            brain.combat.hunger_pending = False
            brain._pending_capture = _PendingCapture(command="help food")
            brain.on_incoming_line("If you are STARVING, seek food immediately.", "If you are STARVING, seek food immediately.")
            brain._pending_capture = None
            self.assertFalse(brain.combat.hunger_pending)
        finally:
            brain.db.close()


if __name__ == "__main__":
    unittest.main()



