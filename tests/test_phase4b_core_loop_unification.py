"""Regression tests for Phase 4B — Core Loop Unification and Live-Readiness Hardening."""

from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any, Optional

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from dod_bot_pkg.area_readiness import AreaReadinessManager
from dod_bot_pkg.blood import BloodConfig, BloodManager
from dod_bot_pkg.brain import BotBrain
from dod_bot_pkg.catalogue import CatalogueManager
from dod_bot_pkg.combat import CombatEngine
from dod_bot_pkg.command_gate import CommandGate
from dod_bot_pkg.config import BotConfig
from dod_bot_pkg.db import BotDatabase, utc_now_iso
from dod_bot_pkg.equipment import EquipmentManager
from dod_bot_pkg.hunting import HuntingManager
from dod_bot_pkg.ladder import AreaLadderManager, KnatSurveyManager
from dod_bot_pkg.login import LoginState
from dod_bot_pkg.mapper import WorldMapper, find_shortest_path
from dod_bot_pkg.orchestrator import BotOrchestrator
from dod_bot_pkg.planner import PlannedTask
from dod_bot_pkg.quests import QuestManager
from dod_bot_pkg.run_analyzer import RunAnalyzer
from dod_bot_pkg.self_improver import SelfImprover
from dod_bot_pkg.skills import SkillsManager
from dod_bot_pkg.supervisor import ActivePlaySupervisor
from dod_bot_pkg.supplies import SuppliesManager
from dod_bot_pkg.survival import SurvivalPlanner


class FakeClock:
    def __init__(self, t: float = 1_750_000_000.0) -> None:
        self.t = float(t)

    def __call__(self) -> float:
        return self.t

    def advance(self, sec: float) -> None:
        self.t += float(sec)


class _DummyPlanner:
    def __init__(self, plan: PlannedTask) -> None:
        self.plan = plan

    def plan_next_task(self, _state: dict[str, Any]) -> PlannedTask:
        return self.plan


class TestPhase4BCoreLoopUnification(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.mono = FakeClock(100.0)
        self.utc = FakeClock(1_750_000_000.0)
        self.db_path = str(Path(self.tmp.name) / "phase4b.db")
        self.db = BotDatabase(self.db_path)

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def _make_gate(self, sent: Optional[list[str]] = None) -> tuple[CommandGate, list[str]]:
        cmds: list[str] = sent if sent is not None else []

        async def transport(cmd: str) -> list[str]:
            cmds.append(cmd)
            return ["Ok."]

        gate = CommandGate(
            self.db,
            transport,
            clock=self.mono,
            wall_clock=self.utc,
        )
        return gate, cmds

    # ------------------------------------------------------------------
    # Req 1: Variety cycle receives reachable, alignment/level/safety filtered candidates
    # ------------------------------------------------------------------
    def test_variety_cycle_receives_filtered_reachable_candidates_and_travels(self) -> None:
        gate, cmds = self._make_gate()
        surv = SurvivalPlanner(self.db, gate, clock=self.mono, wall_clock=self.utc)
        blood = BloodManager(self.db, gate, surv, config=BloodConfig(), clock=self.mono)
        skills = SkillsManager(self.db, gate, surv, blood=blood, wall_clock=self.utc)
        eq = EquipmentManager(self.db, gate, surv, wall_clock=self.utc)
        area_readiness = AreaReadinessManager(self.db, equipment=eq, survival=surv, blood=blood, wall_clock=self.utc)
        mapper = WorldMapper(
            self.db,
            gate,
            clock=self.mono,
            wall_clock=self.utc,
            area_readiness=area_readiness,
        )
        combat = CombatEngine(self.db, gate, surv, clock=self.mono, wall_clock=self.utc)
        ladder = AreaLadderManager(self.db, gate, clock=self.mono)
        knat = KnatSurveyManager(self.db, gate, survival=surv, ladder=ladder, clock=self.mono, wall_clock=self.utc)
        hunting = HuntingManager(self.db, gate, combat=combat, skills=skills, ladder=ladder, area_readiness=area_readiness, wall_clock=self.utc)

        rk_start = self.db.upsert_room(1701, "Keep Entry", "Hobgoblin Keep", exits_raw="north south east")
        rk_safe = self.db.upsert_room(1702, "Western Barracks", "Hobgoblin Keep", exits_raw="south")
        rk_danger = self.db.upsert_room(1703, "Torture Pit", "Hobgoblin Keep", exits_raw="north")
        rk_isolated = self.db.upsert_room(1799, "Secret Vault", "Unknown Ruins", exits_raw="")

        self.db.upsert_room_exit(rk_start, "north", to_room_key=rk_safe, verified=True)
        self.db.upsert_room_exit(rk_start, "south", to_room_key=rk_danger, verified=True)
        self.db.conn.execute("UPDATE rooms SET dangerous = 1, danger_reason = 'test_hazard' WHERE room_key = ?", (rk_danger,))
        self.db.conn.commit()

        # Safe easy candidate in reachable adjacent room
        self.db.upsert_mob(name="a keep rat", mob_level=3, mob_alignment="neutral", consider_text="Easy kill.")
        self.db.record_mob_spawn("a keep rat", rk_safe, 1702, "Hobgoblin Keep")

        # Excluded mobs across criteria:
        # 1) Too high level
        self.db.upsert_mob(name="an armored ogre", mob_level=20, mob_alignment="neutral")
        self.db.record_mob_spawn("an armored ogre", rk_safe, 1702, "Hobgoblin Keep")
        # 2) Boss
        self.db.upsert_mob(name="commander yigos", mob_level=5, mob_alignment="evil")
        self.db.record_mob_spawn("commander yigos", rk_safe, 1702, "Hobgoblin Keep")
        self.db.upsert_mob_danger_stats(mob_name="commander yigos", danger_score=95.0, max_burst=50, avg_dpr=30.0, is_boss=True)
        # 3) Aggro mob
        self.db.upsert_mob(name="a rabid wolf", mob_level=4, aggro=True, mob_alignment="neutral")
        self.db.record_mob_spawn("a rabid wolf", rk_safe, 1702, "Hobgoblin Keep")
        # 4) Alignment-unsafe mob for evil vampire (-1000..-350 alignment rule)
        self.db.conn.execute(
            """
            INSERT INTO alignment_rules (scope_type, scope_name, min_align, max_align, source_help_topic, updated_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            ("class", "Vampire", -1000, -350, "vampire", utc_now_iso()),
        )
        self.db.conn.commit()
        self.db.upsert_mob(name="a demonic cultist", mob_level=3, mob_alignment="evil")
        self.db.record_mob_spawn("a demonic cultist", rk_safe, 1702, "Hobgoblin Keep")
        # 5) Guard & shopkeeper
        self.db.upsert_mob(name="a city guard", mob_level=4, mob_alignment="good")
        self.db.record_mob_spawn("a city guard", rk_safe, 1702, "Hobgoblin Keep")
        self.db.upsert_mob(name="the potion shopkeeper", mob_level=4, mob_alignment="neutral")
        self.db.record_mob_spawn("the potion shopkeeper", rk_safe, 1702, "Hobgoblin Keep")
        # 6) Mob in dangerous room & unreachable room
        self.db.upsert_mob(name="a cave spider", mob_level=3, mob_alignment="neutral")
        self.db.record_mob_spawn("a cave spider", rk_danger, 1703, "Hobgoblin Keep")
        self.db.upsert_mob(name="a dust sprite", mob_level=2, mob_alignment="neutral")
        self.db.record_mob_spawn("a dust sprite", rk_isolated, 1799, "Unknown Ruins")
        # 7) The main target itself (including with article)
        self.db.record_mob_spawn("a hobgoblin sentry", rk_safe, 1702, "Hobgoblin Keep")

        self.db.update_character_vitals(
            char_name="Dracul",
            class_name="Vampire",
            level=5,
            alignment=-700,
            hp_cur=100,
            hp_max=100,
            resource_type="bp",
            resource_cur=80,
            resource_max=100,
            room_key=rk_start,
            room_vnum=1701,
            room_area="Hobgoblin Keep",
            in_combat=0,
        )

        # Configure mapper room sync on north step
        async def transport_with_move(cmd: str) -> list[str]:
            cmds.append(cmd)
            if cmd == "north":
                self.db.update_character_vitals(room_key=rk_safe, room_vnum=1702, room_title="Western Barracks")
                return ["Western Barracks", "Exits: south"]
            return ["Ok."]

        gate._transport_send = transport_with_move

        captured_calls: list[dict[str, Any]] = []

        async def spy_variety(**kwargs: Any) -> dict[str, Any]:
            captured_calls.append(kwargs)
            return {"ran": True, "killed": 1, "xp_recovered": True}

        combat.run_variety_cycle = spy_variety  # type: ignore[method-assign]

        planner = _DummyPlanner(
            PlannedTask(
                task_type="hunting",
                category="hunting",
                reason="XP dropped; variety cycle",
                target="hobgoblin sentry",
                metadata={"action": "variety_cycle", "baseline_xp": 150.0, "trigger_xp": 40},
            )
        )
        cat = CatalogueManager(self.db, gate, surv)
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
            hunting=hunting,
            knat_survey=knat,
            area_readiness=area_readiness,
            is_stopped=lambda: False,
            clock=self.mono,
            wall_clock=self.utc,
        )

        orch.start()
        res = asyncio.run(orch.step_once())
        self.assertTrue(res["executed"])
        self.assertEqual(len(captured_calls), 1)
        cands = captured_calls[0]["candidate_easy_mobs"]
        names = [c["name"] for c in cands]
        self.assertEqual(names, ["a keep rat"])
        self.assertEqual(cands[0]["room_key"], rk_safe)
        self.assertIn("north", cmds)

    # ------------------------------------------------------------------
    # Req 2: Volatile hp_cur regen/DoT does NOT mask stuck loop
    # ------------------------------------------------------------------
    def test_volatile_hp_oscillation_does_not_mask_stuck_detection(self) -> None:
        gate, _ = self._make_gate()
        surv = SurvivalPlanner(self.db, gate, clock=self.mono, wall_clock=self.utc)
        orch = BotOrchestrator(
            db=self.db,
            gate=gate,
            survival=surv,
            combat=CombatEngine(self.db, gate, surv, clock=self.mono, wall_clock=self.utc),
            skills=SkillsManager(self.db, gate, surv, wall_clock=self.utc),
            equipment=EquipmentManager(self.db, gate, surv, wall_clock=self.utc),
            catalogue=CatalogueManager(self.db, gate, surv),
            mapper=WorldMapper(self.db, gate, clock=self.mono, wall_clock=self.utc),
            planner=_DummyPlanner(PlannedTask(task_type="idle", category="hunting", reason="waiting")),
            is_stopped=lambda: False,
            stuck_timeout_sec=300.0,
            clock=self.mono,
            wall_clock=self.utc,
        )
        orch.running = True

        rk = self.db.upsert_room(1716, "Town Square", "Knat")
        base = {"xp_cur": 5000, "room_key": rk, "room_vnum": 1716, "level": 8, "hp_cur": 80}
        self.assertFalse(orch._update_progress_tracking(base))

        # Regen & DoT oscillate hp_cur for 310s without XP, room, or level progress
        stuck = False
        for hp_val in (85, 76, 82, 74, 88):
            self.mono.advance(65.0)
            stuck = orch._update_progress_tracking({**base, "hp_cur": hp_val})
        self.assertTrue(stuck)

        # Gaining XP or moving rooms resets stuck detection
        self.assertFalse(orch._update_progress_tracking({**base, "xp_cur": 5120, "hp_cur": 70}))

    # ------------------------------------------------------------------
    # Req 3: Bounded periodic crawl_remaining_step during active operation
    # ------------------------------------------------------------------
    def test_bounded_periodic_help_crawl_during_active_hunting(self) -> None:
        gate, _ = self._make_gate()
        surv = SurvivalPlanner(self.db, gate, clock=self.mono, wall_clock=self.utc)

        crawl_calls: list[int] = []
        captures_failing = False
        stopped_flag = False

        class StubCrawler:
            is_stopped = lambda _self: stopped_flag  # noqa: E731
            _is_captures_failing = lambda _self: captures_failing  # noqa: E731

            def has_pending_background_crawl(self) -> bool:
                return True

            async def crawl_remaining_step(self, *, max_items: int = 1) -> dict[str, Any]:
                crawl_calls.append(max_items)
                return {"crawled": max_items}

        class StubCombat:
            active_fight = None
            last_victory_info = None

            async def run_combat_step(self, *_args: Any, **_kwargs: Any) -> dict[str, Any]:
                return {"outcome": "ok"}

        rk = self.db.upsert_room(1710, "Keep Yard", "Hobgoblin Keep")
        self.db.update_character_vitals(
            char_name="Nyx",
            level=5,
            hp_cur=100,
            hp_max=100,
            room_key=rk,
            room_vnum=1710,
            in_combat=0,
        )
        for _ in range(10):
            self.db.record_kill("rat", rk, 1710, "Hobgoblin Keep", xp_gained=20)

        orch = BotOrchestrator(
            db=self.db,
            gate=gate,
            survival=surv,
            combat=StubCombat(),
            skills=SkillsManager(self.db, gate, surv, wall_clock=self.utc),
            equipment=EquipmentManager(self.db, gate, surv, wall_clock=self.utc),
            mapper=WorldMapper(self.db, gate, clock=self.mono, wall_clock=self.utc),
            catalogue=CatalogueManager(self.db, gate, surv),
            planner=_DummyPlanner(PlannedTask(task_type="hunting", category="hunting", reason="hunt", target="rat")),
            crawler=StubCrawler(),
            is_stopped=lambda: stopped_flag,
            clock=self.mono,
            wall_clock=self.utc,
            crawl_step_interval_sec=20.0,
        )

        orch.start()
        # Cycle 1: interval satisfied -> runs exactly max_items=1
        asyncio.run(orch.step_once())
        self.assertEqual(crawl_calls, [1])

        # Cycle 2 (5s later < 20s interval): throttled
        self.mono.advance(5.0)
        asyncio.run(orch.step_once())
        self.assertEqual(crawl_calls, [1])

        # Cycle 3: captures failing -> skipped even after interval
        self.mono.advance(25.0)
        captures_failing = True
        asyncio.run(orch.step_once())
        self.assertEqual(crawl_calls, [1])

        # Cycle 4: in_combat=1 -> skipped
        captures_failing = False
        self.db.update_character_vitals(in_combat=1)
        asyncio.run(orch.step_once())
        self.assertEqual(crawl_calls, [1])

        # Cycle 5: OOC + healthy captures + interval passed -> resumes with max_items=1
        self.db.update_character_vitals(in_combat=0)
        asyncio.run(orch.step_once())
        self.assertEqual(crawl_calls, [1, 1])

    # ------------------------------------------------------------------
    # Req 4: Phase 2C migration + clean/confounded separation + legacy fallback
    # ------------------------------------------------------------------
    def test_phase2c_migration_and_confounded_isolation_across_consumers(self) -> None:
        gate, _ = self._make_gate()
        surv = SurvivalPlanner(self.db, gate, clock=self.mono, wall_clock=self.utc)
        eq = EquipmentManager(self.db, gate, surv, wall_clock=self.utc)
        skills = SkillsManager(self.db, gate, surv, wall_clock=self.utc)
        ra = RunAnalyzer(self.db, clock=self.mono)
        si = SelfImprover(
            self.db,
            equipment=eq,
            survival=surv,
            run_analyzer=ra,
            clock=self.mono,
            wall_clock=self.utc,
            default_target_samples=2,
        )
        ar = AreaReadinessManager(self.db, equipment=eq, survival=surv, wall_clock=self.utc)

        rk = self.db.upsert_room(1711, "Keep Hall", "Hobgoblin Keep")
        # Legacy-only fallback when mob_encounters/combat_rounds absent
        self.db.update_character_vitals(
            class_name="Mage",
            level=6,
            hp_cur=100,
            hp_max=100,
            resource_type="mana",
            resource_cur=80,
            resource_max=100,
        )
        ra.start_run("hunting", area="Hobgoblin Keep", target="rat")
        self.db.insert_combat_log(
            mob_name="a rat",
            room_key=rk,
            room_vnum=1711,
            area="Hobgoblin Keep",
            actions=["cast 'magic missile'"],
            damage_dealt_events=1,
            damage_taken=12,
            resource_type="mana",
            resource_used=10,
            resource_gained=0,
            time_to_kill_sec=4.0,
            rounds=1,
            xp_gained=120,
            result="victory",
        )
        legacy_fin = ra.finish_run(outcome="completed")
        legacy_sum = json.loads(legacy_fin["summary_json"])
        self.assertEqual(legacy_sum["telemetry_source"], "legacy_combat_logs")
        self.assertEqual(legacy_fin["kills"], 1)

        leg_skill = skills._compute_combat_log_skill_stats("Mage")
        self.assertIn("magic missile", leg_skill)
        self.assertEqual(leg_skill["magic missile"]["samples"], 1.0)

        leg_res = ar.evaluate_resources_to_continue_leveling(area_name="Hobgoblin Keep")
        self.assertEqual(leg_res["telemetry_source"], "legacy_combat_logs")

        # Now add Phase 2C records (one clean, one confounded)
        ra.start_run("hunting", area="Hobgoblin Keep", target="goblin")
        e_clean = self.db.record_mob_encounter(
            mob_name="a goblin scout",
            outcome="victory",
            utc_epoch=self.utc(),
            duration_sec=5.0,
            rounds=2,
            xp_gained=200,
            damage_taken=20,
            max_burst=12,
            clean_damage_taken=18,
            clean_max_burst=10,
            clean_rounds_count=2,
            confounded_rounds_count=0,
            measurement_confidence="clean",
            area="Hobgoblin Keep",
        )
        r1 = self.db.record_combat_round(
            encounter_id=e_clean,
            encounter_uid="enc-clean-1",
            round_num=1,
            utc_epoch=self.utc(),
            mob_name="a goblin scout",
            res_delta=-12,
            explicit_incoming_dmg=10,
            explicit_outgoing_dmg=28,
            clean_incoming_dmg=10,
            confounded=False,
        )
        self.db.record_combat_round_event(
            encounter_id=e_clean,
            encounter_uid="enc-clean-1",
            round_id=r1,
            round_num=1,
            category="player_damage_dealt",
            event_kind="spell_hit",
            attack="chill touch",
            amount=28,
            amount_known=True,
            plain_text="Your chill touch freezes a goblin scout for 28 damage.",
        )

        # Confounded encounter (high DoT/multi-mob distortion -> MUST NOT enter clean damage stats)
        e_conf = self.db.record_mob_encounter(
            mob_name="a goblin berserker",
            outcome="death",
            utc_epoch=self.utc() + 10,
            duration_sec=4.0,
            rounds=1,
            xp_gained=0,
            damage_taken=999,
            max_burst=999,
            clean_damage_taken=None,
            clean_max_burst=None,
            clean_rounds_count=0,
            confounded_rounds_count=1,
            dot_damage_observed=True,
            multi_opponent_observed=True,
            measurement_confidence="confounded",
            area="Hobgoblin Keep",
        )
        r_conf = self.db.record_combat_round(
            encounter_id=e_conf,
            encounter_uid="enc-conf-1",
            round_num=1,
            utc_epoch=self.utc() + 10,
            mob_name="a goblin berserker",
            actor="a goblin shaman",
            round_start_hp=90,
            round_end_hp=0,
            hp_delta=-90,
            res_delta=-15,
            explicit_incoming_dmg=90,
            explicit_outgoing_dmg=5,
            explicit_dot_dmg=30,
            clean_incoming_dmg=None,
            confounded=True,
            confound_reasons=["multi_opponent", "dot"],
            opponents=["a goblin berserker", "a goblin shaman"],
        )
        self.db.record_combat_round_event(
            encounter_id=e_conf,
            encounter_uid="enc-conf-1",
            round_id=r_conf,
            round_num=1,
            category="dot_damage",
            event_kind="poison",
            attributed_mob="a goblin shaman",
            amount=30,
            amount_known=True,
            plain_text="You suffer 30 poison damage.",
        )
        self.db.record_combat_round_event(
            encounter_id=e_conf,
            encounter_uid="enc-conf-1",
            round_id=r_conf,
            round_num=1,
            category="skill_failure",
            event_kind="spell_fail",
            attack="chill touch",
            plain_text="You lost your concentration!",
        )

        # RunAnalyzer prefers Phase 2C over legacy
        p2c_fin = ra.finish_run(outcome="died")
        p2c_sum = json.loads(p2c_fin["summary_json"])
        self.assertEqual(p2c_sum["telemetry_source"], "phase2c")
        self.assertEqual(p2c_fin["kills"], 1)
        self.assertEqual(p2c_fin["deaths"], 1)
        self.assertEqual(p2c_sum["clean_encounters"], 1)
        self.assertEqual(p2c_sum["confounded_encounters"], 1)

        death_info = ra.analyze_death()
        self.assertEqual(death_info["evidence"]["telemetry_source"], "phase2c")
        self.assertEqual(death_info["mob_name"], "a goblin berserker")
        self.assertTrue(death_info["evidence"]["dot_hit"])
        self.assertTrue(death_info["evidence"]["burst_confounded"])

        # SkillsManager uses Phase 2C and ignores confounded round damage/fails
        p2c_skill = skills._compute_combat_log_skill_stats("Mage")
        self.assertNotIn("magic missile", p2c_skill)
        self.assertEqual(p2c_skill["chill touch"]["samples"], 1.0)
        self.assertEqual(p2c_skill["chill touch"]["fails"], 0.0)
        self.assertGreater(p2c_skill["chill touch"]["dmg_per_res"], 0.0)

        # AreaReadiness uses clean damage only (18) rather than confounded 999
        p2c_res = ar.evaluate_resources_to_continue_leveling(area_name="Hobgoblin Keep")
        self.assertEqual(p2c_res["telemetry_source"], "phase2c")
        self.assertEqual(p2c_res["clean_damage_samples"], 1)
        self.assertEqual(p2c_res["confounded_samples"], 1)
        self.assertLess(p2c_res["needed_hp"], 100)

        # SelfImprover metrics & proposals never consume confounded damage (999 dmg victory must NOT trigger hp_dipped_near_flee)
        logs_conf_death = si._query_combat_logs(scope="mob:a goblin berserker")
        m_conf_death = si._compute_window_metrics(logs_conf_death, hp_max=100)
        self.assertEqual(m_conf_death["clean_damage_samples"], 0)
        self.assertEqual(m_conf_death["confounded_samples"], 1)
        self.assertEqual(m_conf_death["avg_dmg"], 0.0)
        self.assertEqual(m_conf_death["max_dmg"], 0)

        self.db.record_mob_encounter(
            mob_name="a confounded slime",
            outcome="victory",
            utc_epoch=self.utc() + 20,
            duration_sec=5.0,
            rounds=1,
            xp_gained=150,
            damage_taken=999,
            max_burst=999,
            clean_damage_taken=None,
            clean_max_burst=None,
            clean_rounds_count=0,
            confounded_rounds_count=1,
            dot_damage_observed=True,
            measurement_confidence="confounded",
            area="Hobgoblin Keep",
        )
        logs_conf_win = si._query_combat_logs(scope="mob:a confounded slime")
        m_conf_win = si._compute_window_metrics(logs_conf_win, hp_max=100)
        self.assertEqual(m_conf_win["clean_damage_samples"], 0)
        self.assertEqual(m_conf_win["confounded_samples"], 1)
        self.assertEqual(m_conf_win["avg_dmg"], 0.0)
        self.assertEqual(m_conf_win["max_dmg"], 0)
        prop = si._maybe_propose_combat_survival(
            scope="mob:a confounded slime",
            logs=logs_conf_win,
            window=m_conf_win,
            hp_max=100,
        )
        self.assertIsNone(prop)

    # ------------------------------------------------------------------
    # Req 5: SelfImprover.recheck_blocked_goals() Phase 2B exit re-evaluation
    # ------------------------------------------------------------------
    def test_recheck_blocked_goals_reevaluates_phase2b_exits_safely(self) -> None:
        gate, _ = self._make_gate()
        surv = SurvivalPlanner(self.db, gate, clock=self.mono, wall_clock=self.utc)
        si = SelfImprover(self.db, survival=surv, clock=self.mono, wall_clock=self.utc)

        rk_a = self.db.upsert_room(1801, "Gatehouse", "Keep")
        rk_b = self.db.upsert_room(1802, "Upper Tower", "Keep")
        rk_c = self.db.upsert_room(1803, "Collapsed Tunnel", "Keep")
        rk_d = self.db.upsert_room(1804, "Misty Gate", "Keep")
        self.db.upsert_room_exit(rk_a, "north", to_room_key=rk_b, verified=True)
        self.db.upsert_room_exit(rk_a, "east", to_room_key=rk_c, verified=True)
        self.db.upsert_room_exit(rk_a, "west", to_room_key=rk_d, verified=True)

        self.db.update_character_vitals(level=2, hp_cur=100, hp_max=100)
        # Level-gated exit requiring level 5
        self.db.record_exit_failure(rk_a, "north", "You must be level 5 to enter there.", now_utc=self.utc())
        # Permanent block
        self.db.record_exit_failure(rk_a, "east", "Alas, you cannot go that way.", now_utc=self.utc())
        # Cooldown-active temporary failure
        self.db.record_exit_failure(rk_a, "west", "Something blocks the passage.", now_utc=self.utc())

        # At level 2 immediately -> nothing reprobable yet
        res_early = si.recheck_blocked_goals()
        self.assertEqual(res_early["blocked_exits_checked"], 2)  # permanent exit excluded
        self.assertEqual(res_early["reprobable_exits_count"], 0)

        # Level up to 6 and advance past cooldowns -> north & west become reprobable; east stays permanent
        self.db.update_character_vitals(level=6)
        self.utc.advance(400.0)
        res_ready = si.recheck_blocked_goals()
        dirs = {e["direction"] for e in res_ready["reprobable_exits"]}
        self.assertIn("north", dirs)
        self.assertIn("west", dirs)
        self.assertNotIn("east", dirs)

        east_row = self.db.get_room_exit(rk_a, "east")
        self.assertEqual(int(east_row["is_permanent"]), 1)

    # ------------------------------------------------------------------
    # Req 6: char_level & now_utc propagation through find_shortest_path
    # ------------------------------------------------------------------
    def test_char_level_and_now_utc_propagated_across_pathfinding_callers(self) -> None:
        gate, _ = self._make_gate()
        surv = SurvivalPlanner(self.db, gate, clock=self.mono, wall_clock=self.utc)
        eq = EquipmentManager(self.db, gate, surv, wall_clock=self.utc)
        sup = SuppliesManager(self.db, gate, equipment=eq, auto_seed=False, wall_clock=self.utc)
        skills = SkillsManager(self.db, gate, surv, wall_clock=self.utc)
        quests = QuestManager(self.db, gate, surv, skills=skills, wall_clock=self.utc)
        mapper = WorldMapper(self.db, gate, clock=self.mono, wall_clock=self.utc)
        ladder = AreaLadderManager(self.db, gate, clock=self.mono)
        knat = KnatSurveyManager(self.db, gate, equipment=eq, supplies=sup, survival=surv, ladder=ladder, clock=self.mono, wall_clock=self.utc)
        supervisor = ActivePlaySupervisor(self.db, gate, survival=surv, mapper=mapper, clock=self.mono, wall_clock=self.utc)

        rk_a = self.db.upsert_room(1901, "Hub", "Knat", exits_raw="north")
        rk_b = self.db.upsert_room(
            1902,
            "Mage Guild",
            "Knat",
            exits_raw="south",
            mobs_seen=["Mage Guildmaster"],
        )
        self.db.conn.execute("UPDATE rooms SET is_quest_hub = 1 WHERE room_key = ?", (rk_b,))
        self.db.conn.commit()
        self.db.upsert_room_exit(rk_a, "north", to_room_key=rk_b, verified=True)

        # Level-5 gated exit on north
        self.db.update_character_vitals(level=3, room_key=rk_a, room_vnum=1901, room_area="Knat", class_name="Mage")
        self.db.record_exit_failure(rk_a, "north", "You must be level 5 to enter there.", now_utc=self.utc())

        # Direct find_shortest_path honors explicit char_level override
        self.assertIsNone(find_shortest_path(self.db, rk_a, rk_b, char_level=3, now_utc=self.utc()))
        self.assertIsNotNone(find_shortest_path(self.db, rk_a, rk_b, char_level=6, now_utc=self.utc()))

        # Populate hub / quest / trainer / shop / regen targets in rk_b at level 3 (blocked)
        self.db.upsert_skill("Mage", "spell", 1, "fireball", 0)
        self.db.upsert_regen_room(room_key=rk_b, room_title="Mage Guild", area="Knat", regen_multiplier=2.0)
        self.db.upsert_quest_giver(room_key=rk_b, mob_name="Quest Clerk", area="Knat", trigger_text="say quest", requested_phrase="quest")
        skey = self.db.upsert_shop("Alder", rk_b, 1902, "Knat", "1. book of the lands - 5 gold")
        self.db.upsert_shop_item(skey, "book of the lands", 5, "gold", 1, "unlimited", "1. book of the lands - 5 gold")
        self.db.update_character_vitals(gold=100, total_copper=10000)

        self.assertIsNone(mapper.find_nearest_safe_quest_hub(rk_a))
        self.assertIsNone(quests.find_nearest_safe_quest_acceptor())
        self.assertFalse(sup.plan_book_of_the_lands_purchase()["ready"])
        self.assertIsNone(surv.find_best_regen_room())
        self.assertIsNone(asyncio.run(skills.find_class_trainer(class_name="Mage", from_room_key=rk_a)))

        # Raise level to 6 -> level gate lifts cleanly for all callers
        self.db.update_character_vitals(level=6)
        self.assertIsNotNone(mapper.find_nearest_safe_quest_hub(rk_a))
        self.assertIsNotNone(quests.find_nearest_safe_quest_acceptor())
        self.assertTrue(sup.plan_book_of_the_lands_purchase()["ready"])
        self.assertIsNotNone(surv.find_best_regen_room())
        tr_loc = asyncio.run(skills.find_class_trainer(class_name="Mage", from_room_key=rk_a))
        self.assertIsNotNone(tr_loc)
        self.assertEqual(tr_loc.room_key, rk_b)
        self.assertEqual(self.utc(), supervisor._now_utc())
        self.assertEqual(self.utc(), knat._now_utc())
        self.assertEqual(self.utc(), eq._now_utc())

        # Temporary cooldown gate uses injected wall_clock / now_utc
        self.db.clear_exit_failure(rk_a, "north")
        self.db.record_exit_failure(rk_a, "north", "Something blocks the passage.", now_utc=self.utc())
        self.assertIsNone(mapper.find_nearest_safe_quest_hub(rk_a))
        self.utc.advance(400.0)
        self.assertIsNotNone(mapper.find_nearest_safe_quest_hub(rk_a))

    # ------------------------------------------------------------------
    # Req 7 & 8: Live login-prompt attach + already-logged-in attach + Phase 3B seeding in BotBrain.__init__
    # ------------------------------------------------------------------
    def test_brain_init_seeds_phase3b_idempotently_and_handles_live_login_attach(self) -> None:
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
            json.dumps({"characters": {"lyra": {"account_or_name": "Lyra", "password": "pw_secret_42"}}}),
            encoding="utf-8",
        )
        db_file = str(Path(self.tmp.name) / "brain_boot.db")
        cfg = BotConfig(
            db_path=db_file,
            profiles_path=str(profiles_path),
            credentials_path=str(creds_path),
            non_combat_min_delay=0.0,
            non_combat_max_delay=0.0,
        )

        # Req 8: Fresh BotBrain.__init__ idempotently seeds 26 Phase 3B claims
        brain1 = BotBrain(cfg, clock=self.mono, wall_clock=self.utc)
        try:
            self.assertEqual(brain1.knowledge_seed_summary["claims_created"], 26)
            self.assertEqual(brain1.knowledge_seed_summary["claims_duplicate"], 0)
            self.assertEqual(brain1.knowledge_seed_summary["claims_unchanged"], 0)
            all_claims = brain1.db.query_knowledge_claims(limit=100)
            self.assertEqual(len(all_claims), 26)
            self.assertTrue(all(c["verification_status"] in ("unverified", "ambiguous") for c in all_claims))
        finally:
            brain1.db.close()

        # Restarting BotBrain on same DB creates 0 new/duplicate claims (26 unchanged)
        brain2 = BotBrain(cfg, clock=self.mono, wall_clock=self.utc)
        try:
            self.assertEqual(brain2.knowledge_seed_summary["claims_created"], 0)
            self.assertEqual(brain2.knowledge_seed_summary["claims_duplicate"], 0)
            self.assertEqual(brain2.knowledge_seed_summary["claims_unchanged"], 26)
            self.assertEqual(len(brain2.db.query_knowledge_claims(limit=100)), 26)

            # Req 7A: Attached with initially_logged_in=True, then MUD emits live login prompt
            sent_cmds: list[str] = []

            class DummyWriter:
                def is_closing(self) -> bool:
                    return False

                def write(self, data: bytes) -> None:
                    msg = json.loads(data.decode("utf-8"))
                    if "cmd" in msg:
                        sent_cmds.append(msg["cmd"])
                    if brain2._pending_capture is not None:
                        brain2._pending_capture.done.set()

                async def drain(self) -> None:
                    return

            brain2.writer = DummyWriter()  # type: ignore[assignment]
            brain2.kill_switch_active = False

            async def simulate_live_login_attach() -> None:
                brain2.on_incoming_line(
                    "Enter your character's name or type NEW:",
                    "Enter your character's name or type NEW:",
                )
                await asyncio.sleep(0.05)
                self.assertFalse(brain2.login.is_logged_in)
                self.assertEqual(brain2.login.state, LoginState.WAIT_PASSWORD)

                brain2.on_incoming_line("Password:", "Password:")
                await asyncio.sleep(0.05)
                self.assertEqual(brain2.login.state, LoginState.MOTD_INFO)

                brain2.on_incoming_line("Press [ENTER]", "Press [ENTER]")
                await asyncio.sleep(0.05)
                self.assertEqual(brain2.login.state, LoginState.ENTERING_WORLD)

                brain2.on_incoming_line(
                    "[BOT|90/90hp 40/40m 0/0bp 100/100mv 0 10/100 Day Room:<#1716> ] >",
                    "[BOT|90/90hp 40/40m 0/0bp 100/100mv 0 10/100 Day Room:<#1716> ] >",
                    is_prompt_hint=True,
                )
                await asyncio.sleep(0.05)
                self.assertTrue(brain2.login.is_logged_in)

            asyncio.run(simulate_live_login_attach())
            self.assertEqual(sent_cmds, ["lyra", "pw_secret_42", ""])
            cmd_logs = brain2.db.conn.execute("SELECT command, error_detail, response_excerpt FROM command_log").fetchall()
            self.assertFalse(any("pw_secret_42" in str(r["command"] or "") + str(r["error_detail"] or "") + str(r["response_excerpt"] or "") for r in cmd_logs))
        finally:
            brain2.db.close()

        # Req 7B: Pre-prompt unknown login screen halts immediately even when initially_logged_in=True
        brain3 = BotBrain(cfg, clock=self.mono, wall_clock=self.utc)
        try:
            brain3.kill_switch_active = False

            async def simulate_unknown_login_attach() -> None:
                brain3.on_incoming_line(
                    "That character is already playing.",
                    "That character is already playing.",
                )
                await asyncio.sleep(0.05)

            asyncio.run(simulate_unknown_login_attach())
            self.assertFalse(brain3.login.is_logged_in)
            self.assertEqual(brain3.login.state, LoginState.ERROR_UNKNOWN_SCREEN)
            self.assertTrue(brain3.kill_switch_active)
        finally:
            brain3.db.close()


if __name__ == "__main__":
    unittest.main()
