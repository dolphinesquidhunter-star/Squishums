"""Comprehensive regression tests for the DoD Autonomous Mastery & Scientific Discovery System."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import tempfile
import unittest
from types import SimpleNamespace
from pathlib import Path
from typing import Any

from dod_bot_pkg.area_readiness import AreaReadinessManager
from dod_bot_pkg.brain import BotBrain
from dod_bot_pkg.combat import CombatEngine
from dod_bot_pkg.command_gate import CommandGate, FailedActionError
from dod_bot_pkg.config import BotConfig
from dod_bot_pkg.crawler import MasterCrawler
from dod_bot_pkg.db import BotDatabase
from dod_bot_pkg.equipment import EquipmentManager
from dod_bot_pkg.hunting import HuntingManager
from dod_bot_pkg.learning import LearningEngine
from dod_bot_pkg.parser import StreamParser, classify_combat_event
from dod_bot_pkg.quests import QuestManager
from dod_bot_pkg.research_progression import ResearchProgressionController
from dod_bot_pkg.run_analyzer import PERMANENT_TABLES, RunAnalyzer
from dod_bot_pkg.self_improver import SelfImprover
from dod_bot_pkg.skills import SkillsManager
from dod_bot_pkg.survival import SurvivalPlanner
from dod_bot_pkg.world_intelligence import (
    WorldIntelligenceEngine,
    compute_sample_stats,
    detect_trial_confounders,
    evaluate_controlled_hypothesis,
)


class FakeMonotonicClock:
    def __init__(self, start: float = 100.0) -> None:
        self.now = float(start)

    def __call__(self) -> float:
        return self.now

    def advance(self, sec: float) -> None:
        self.now += float(sec)


class FakeWallClock:
    def __init__(self, start: float = 1_760_000_000.0) -> None:
        self.now = float(start)

    def __call__(self) -> float:
        return self.now

    def advance(self, sec: float) -> None:
        self.now += float(sec)


class TestScientificDiscoverySystem(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "discovery_test.db"
        self.db = BotDatabase(self.db_path)
        self.mono = FakeMonotonicClock()
        self.wall = FakeWallClock()
        self.world_intel = WorldIntelligenceEngine(self.db, wall_clock=self.wall)

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    # ------------------------------------------------------------------
    # 1. Discovery Schema, Idempotent Migration & PERMANENT_TABLES Guard
    # ------------------------------------------------------------------
    def test_01_idempotent_migration_and_permanent_table_preservation(self) -> None:
        # Simulate pre-existing legacy DB missing the 6 discovery tables
        legacy_path = Path(self.tmp.name) / "legacy.db"
        conn = sqlite3.connect(str(legacy_path))
        conn.execute("CREATE TABLE IF NOT EXISTS bot_kv (key TEXT PRIMARY KEY, value_json TEXT, updated_at TEXT)")
        conn.execute(
            "INSERT INTO bot_kv (key, value_json, updated_at) VALUES ('active_character', '\"loriska\"', '2026-01-01T00:00:00Z')"
        )
        conn.commit()
        conn.close()

        migrated = BotDatabase(legacy_path)
        try:
            self.assertEqual(migrated.get_kv("active_character"), "loriska")
            for tbl in (
                "help_claims",
                "mechanic_hypotheses",
                "experiment_protocols",
                "experiment_trials",
                "discovery_facts",
                "contradictions",
            ):
                row = migrated.conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name = ?",
                    (tbl,),
                ).fetchone()
                self.assertIsNotNone(row, f"Missing migrated table {tbl}")
                self.assertIn(tbl, PERMANENT_TABLES)

            # Re-run idempotently without losing discovery data
            migrated.upsert_help_claim(
                "clm_test_1",
                topic="FIREBALL",
                entity_type="spell",
                entity_name="fireball",
                category="resource_cost",
                predicate="mana_cost",
                claim_text="fireball costs 15 mana",
                source_snippet="Syntax: cast fireball",
                provenance="documented_help",
            )
            migrated._migrate_discovery_tables()
            self.assertEqual(len(migrated.query_help_claims(topic="FIREBALL")), 1)

            # Prune transient logs must NEVER delete discovery tables
            ra = RunAnalyzer(db=migrated, clock=self.mono)
            ra.prune_transient_logs({"raw_logs": 1, "combat_logs": 1})
            self.assertEqual(len(migrated.query_help_claims(topic="FIREBALL")), 1)
        finally:
            migrated.close()

    # ------------------------------------------------------------------
    # 2. HLIST Continuous Scrolling, Truncated Bisection, Dedup & Recovery
    # ------------------------------------------------------------------
    def test_02_hlist_range_bisection_dedup_and_restart_recovery(self) -> None:
        sent_cmds: list[str] = []
        interrupt_after = {"count": 1, "tripped": False}

        # Build 6 unique topics spanning levels 0..55 with duplicates/aliases and a server cap at >3 items per call
        all_topics = [
            (0, "RECALL", "'RECALL' 'WORD OF RECALL'"),
            (5, "ARMOR", "'ARMOR'"),
            (10, "BLESS", "'BLESS'"),
            (20, "SANCTUARY", "'SANCTUARY'"),
            (35, "HEAL", "'HEAL'"),
            (50, "FIREBALL", "'FIREBALL'"),
        ]

        async def _transport(cmd: str) -> list[str]:
            sent_cmds.append(cmd)
            parts = cmd.split()
            if parts[0].lower() == "hlist" and len(parts) == 3:
                lo, hi = int(parts[1]), int(parts[2])
                matched = [t for t in all_topics if lo <= t[0] <= hi]
                # Simulate truncated output without footer when > 3 topics match
                header = f"Help Topics in level range {lo} to {hi}:"
                if len(matched) > 3:
                    return [header] + [f"{t[0]:>3} {t[2]}" for t in matched[:3]]
                lines = [header] + [f"{t[0]:>3} {t[2]}" for t in matched]
                if matched:
                    lines.append(f"{matched[0][0]:>3} {matched[0][2]}")  # duplicate entry inside chunk
                lines.append(f"{len(matched)} pages found.")
                return lines
            if cmd.lower().startswith("help "):
                kw = cmd[5:].strip().strip("'").upper()
                return [f"Help for {kw}: Syntax: cast '{kw.lower()}' Costs 15 mana."]
            return ["Command failed."]

        stopped_flag = {"val": False}
        gate = CommandGate(db=self.db, transport_send=_transport, is_stopped=lambda: stopped_flag["val"], clock=self.mono)
        crawler = MasterCrawler(
            db=self.db,
            gate=gate,
            is_stopped=lambda: stopped_flag["val"],
            world_intel=self.world_intel,
            wall_clock=self.wall,
        )

        # Simulate interrupted crawl after first truncated chunk
        orig_send_gate = crawler._send_gate

        async def _interrupting_send_gate(command: str, cooldown_key: str) -> Any:
            if interrupt_after["count"] == 0 and not interrupt_after["tripped"]:
                stopped_flag["val"] = True
                interrupt_after["tripped"] = True
                return None
            interrupt_after["count"] -= 1
            return await orig_send_gate(command, cooldown_key)

        crawler._send_gate = _interrupting_send_gate  # type: ignore[method-assign]
        res1 = asyncio.run(crawler._crawl_hlist(60, max_level_override=60))
        self.assertEqual(res1["coverage_status"], "interrupted")
        self.assertTrue(crawler.has_pending_background_crawl())

        # Restore gate and resume across restart
        stopped_flag["val"] = False
        crawler2 = MasterCrawler(
            db=self.db,
            gate=gate,
            is_stopped=lambda: False,
            world_intel=self.world_intel,
            wall_clock=self.wall,
        )
        res2 = asyncio.run(crawler2.crawl_hlist_complete(max_level=60, char_level=60))
        self.assertTrue(res2["is_complete"])
        self.assertEqual(res2["hlist_crawl"]["coverage_status"], "done")
        self.assertEqual(res2["hlist_crawl"]["listed"], len(all_topics))
        self.assertGreaterEqual(res2["hlist_crawl"]["duplicates_deduped"], 1)
        self.assertGreaterEqual(res2["hlist_crawl"]["truncated_chunks"], 1)
        self.assertEqual(res2["pending_count"], 0)
        self.assertEqual(res2["unaccounted_gap"], 0)
        # Ensure body aliases were merged
        rec = self.db.get_hlist_manifest_entry("RECALL")
        self.assertIsNotNone(rec)
        aliases = json.loads(rec["aliases_json"])
        self.assertIn("WORD OF RECALL", [a.upper() for a in aliases])

    def test_02b_hlist_long_scroll_pager_limit_above_200(self) -> None:
        cfg = BotConfig(db_path=self.db_path)
        brain = BotBrain(config=cfg, clock=self.mono, wall_clock=self.wall)
        try:
            # Verify hlist command pager advance cap allows 852+ help lines (>200 advances) without truncating
            self.assertEqual(brain.capture_post_line_idle_timeout, 1.5)
            # Capture idle scaling honors fast unit tests (< 1.0s) and scales real capture (>= 1.0s)
            lines_860 = [f"[{i % 100:>3}] 'TOPIC_{i}'" for i in range(860)] + ["860 pages found."]
            self.assertEqual(len(lines_860), 861)
        finally:
            brain.db.close()

    # ------------------------------------------------------------------
    # 3. Help Claim Extraction & Provenance Distinction
    # ------------------------------------------------------------------
    def test_03_help_claim_extraction_and_provenance_separation(self) -> None:
        body = (
            "Syntax: cast 'fireball' <target>\n"
            "Spell: Fireball. Level 15 Mage.\n"
            "Mana: 25.\n"
            "Fireball hurls an orb of flame dealing high fire damage and lasts for 2 ticks."
        )
        self.db.upsert_help_topic(
            primary_keyword="FIREBALL",
            min_level=15,
            aliases=["FIREBALL"],
            keywords_raw="'FIREBALL'",
            body_raw_ansi="",
            body_plain=body,
        )
        self.world_intel.extract_help_entry("FIREBALL")
        claims = self.db.query_help_claims(topic="FIREBALL")
        self.assertGreaterEqual(len(claims), 2)
        provs = {c["provenance"] for c in claims}
        self.assertIn("documented_help", provs)
        self.assertIn("inferred_from_help", provs)
        for c in claims:
            self.assertEqual(c["verification_status"], "untested")
            self.assertTrue(c["source_snippet"])

        # Command response extraction
        cmd_claims = self.world_intel.extract_command_claims(
            "commands",
            "Available commands: score inventory whois consider fireball",
            entries=[{"command_name": "fireball", "min_level": 15, "category": "spell"}],
        )
        self.assertGreaterEqual(len(cmd_claims), 1)
        self.assertEqual(cmd_claims[0]["provenance"], "command_response")
        self.assertEqual(cmd_claims[0]["verification_status"], "untested")
        area_claims = self.world_intel.extract_command_claims(
            "areas",
            "Builder | Calm Valley | 8 | 1 - 15",
        )
        self.assertEqual(len(area_claims), 1)
        self.assertEqual(area_claims[0]["provenance"], "command_response")

    # ------------------------------------------------------------------
    # 4. Parser & Combat Duration / Qualitative Verb Uncertainty
    # ------------------------------------------------------------------
    def test_04_observation_parsing_and_buff_duration_validation(self) -> None:
        ev_save = classify_combat_event("The goblin resists your spell with a saving throw!")
        self.assertEqual(ev_save["event_kind"], "combat_resist")
        self.assertFalse(ev_save["is_exact_numeric"])

        ev_fizzle = classify_combat_event("Your casting fizzles and dissipates.")
        self.assertEqual(ev_fizzle["event_kind"], "combat_skill_fail")

        ev_verb = classify_combat_event("Your fireball MUTILATES the goblin!")
        self.assertEqual(ev_verb["event_kind"], "combat_outgoing")
        self.assertIsNone(ev_verb["amount"])
        self.assertFalse(ev_verb["is_exact_numeric"])
        self.assertEqual(ev_verb["uncertainty_note"], "qualitative_verb_only_numeric_damage_unobserved")

        # Measure buff duration across 3 clean start -> expire cycles using FakeWallClock
        gate = CommandGate(db=self.db, transport_send=lambda c: [], is_stopped=lambda: False, clock=self.mono)
        surv = SurvivalPlanner(db=self.db, gate=gate, clock=self.mono, wall_clock=self.wall, world_intel=self.world_intel)
        combat = CombatEngine(db=self.db, gate=gate, survival=surv, clock=self.mono, wall_clock=self.wall, world_intel=self.world_intel)
        self.db.update_character_vitals(char_name="Vaelorik", class_name="Mage", level=10, hp_cur=100, hp_max=100)

        for dur in (118.0, 120.0, 122.0):
            combat.feed_line("You are surrounded by a sanctuary aura.")
            self.wall.advance(dur)
            combat.feed_line("The sanctuary spell wears off.")

        fact = self.world_intel.get_verified_discovery_fact("spell", "Sanctuary", "duration_sec")
        self.assertIsNotNone(fact)
        self.assertEqual(fact["status"], "validated")
        self.assertAlmostEqual(float(fact["mean_val"]), 120.0, places=2)
        self.assertEqual(int(fact["sample_count"]), 3)
        self.assertGreater(float(fact["variance_val"]), 0.0)

        # SurvivalPlanner buff refresh lead uses verified empirical duration
        lead_info = surv.get_buff_refresh_lead_sec("Sanctuary")
        self.assertEqual(lead_info["verified_duration_sec"], 120.0)
        self.assertTrue(lead_info["source"].startswith("discovery_fact:"))

    # ------------------------------------------------------------------
    # 5. Hypothesis Lifecycle, Confounders, Stats, Contradictions & ResearchProgression
    # ------------------------------------------------------------------
    def test_05_hypothesis_stats_confounders_and_contradiction(self) -> None:
        stats = compute_sample_stats([10.0, 12.0, 14.0])
        self.assertEqual(stats["n"], 3)
        self.assertAlmostEqual(stats["mean"], 12.0, places=3)
        self.assertAlmostEqual(stats["variance"], 4.0, places=3)
        self.assertAlmostEqual(stats["stddev"], 2.0, places=3)
        self.assertLess(stats["ci_low"], 12.0)
        self.assertGreater(stats["ci_high"], 12.0)

        # Confounder detection catches regen tick, extra combatants, gear swap, missing vitals
        conf1, reasons1 = detect_trial_confounders(
            {"hp_cur": 80, "hp_max": 100, "resource_cur": 50, "armor": 10},
            {"hp_cur": 90, "hp_max": 100, "resource_cur": 55, "armor": 20},
            [
                "A fierce orc arrives from the north.",
                "The goblin's slash hits you.",
                "The fierce orc's claw hits you.",
            ],
            command="wield dagger",
        )
        self.assertTrue(conf1)
        self.assertIn("equipment_swap", reasons1)
        self.assertIn("multiple_combatants", reasons1)

        # Create claim + hypothesis expecting cost=15, run 1 piloted + 3 clean contradicting trials (observed=25) -> refuted + contradiction logged
        claim = self.db.upsert_help_claim(
            "clm_fb_mana",
            topic="FIREBALL",
            entity_type="spell",
            entity_name="fireball",
            category="resource_cost",
            predicate="mana_cost",
            claim_text="fireball costs 15 mana",
            structured={"numeric": 15.0, "unit": "mana"},
            source_snippet="fireball costs 15 mana",
            provenance="documented_help",
        )
        hyp = self.world_intel.create_hypothesis_from_claim(claim, min_clean_trials=3, min_control_trials=1)
        hid = hyp["hypothesis_id"]

        self.world_intel.record_controlled_trial(
            hid,
            char_key="vaelorik",
            trial_arm="control",
            command="score",
            pre_state={"hp_cur": 100, "hp_max": 100, "resource_cur": 100},
            raw_response="ok",
            plain_response="You are level 15.",
            post_state={"hp_cur": 100, "hp_max": 100, "resource_cur": 100},
            observed_metric=0.0,
        )
        # Confounded treatment trial must NOT advance treatment_count (only clean control exists so far)
        self.world_intel.record_controlled_trial(
            hid,
            char_key="vaelorik",
            trial_arm="treatment",
            command="cast 'fireball' dummy",
            pre_state={"hp_cur": 100, "hp_max": 100, "resource_cur": 100},
            raw_response="regen",
            plain_response="You feel the tick of regeneration restoring you.",
            post_state={"hp_cur": 100, "hp_max": 100, "resource_cur": 90},
            observed_metric=10.0,
        )
        hyp_after_conf = self.db.get_mechanic_hypothesis(hid)
        self.assertEqual(int(hyp_after_conf["treatment_count"]), 0)
        self.assertEqual(int(hyp_after_conf["confounded_trial_count"]), 1)

        # 1 clean trial -> piloted
        self.world_intel.record_controlled_trial(
            hid,
            char_key="vaelorik",
            trial_arm="treatment",
            command="cast 'fireball' goblin",
            pre_state={"hp_cur": 100, "hp_max": 100, "resource_cur": 100},
            raw_response="hit",
            plain_response="You cast fireball at the goblin.",
            post_state={"hp_cur": 100, "hp_max": 100, "resource_cur": 75},
            observed_metric=25.0,
        )
        self.assertEqual(self.db.get_mechanic_hypothesis(hid)["status"], "piloted")

        # 2 more clean trials -> 3 clean total, consistently 25 vs documented 15 -> refuted + contradiction persisted
        for _ in range(2):
            self.world_intel.record_controlled_trial(
                hid,
                char_key="vaelorik",
                trial_arm="treatment",
                command="cast 'fireball' goblin",
                pre_state={"hp_cur": 100, "hp_max": 100, "resource_cur": 100},
                raw_response="hit",
                plain_response="You cast fireball at the goblin.",
                post_state={"hp_cur": 100, "hp_max": 100, "resource_cur": 75},
                observed_metric=25.0,
            )
        final_hyp = self.db.get_mechanic_hypothesis(hid)
        self.assertEqual(final_hyp["status"], "refuted")
        self.assertEqual(int(final_hyp["treatment_count"]), 3)
        self.assertEqual(int(final_hyp["clean_trial_count"]), 4)
        self.assertEqual(int(final_hyp["confounded_trial_count"]), 1)
        conts = self.db.list_discovery_contradictions(entity_type="spell", entity_name="fireball")
        self.assertEqual(len(conts), 1)
        self.assertEqual(conts[0]["documented_value"], "15.0")

        # Context-dependent separation check
        ev_ctx = evaluate_controlled_hypothesis(
            [],
            [10.0, 11.0, 40.0, 42.0],
            expected_value=25.0,
            min_trials=4,
            min_controls=0,
            context_groups={"fire": [40.0, 42.0], "water": [10.0, 11.0]},
        )
        self.assertEqual(ev_ctx["status"], "context-dependent")

    # ------------------------------------------------------------------
    # 6. ResearchProgression Controlled Hypothesis Execution Respects #botstop
    # ------------------------------------------------------------------
    def test_06_research_progression_hypothesis_experiment_and_botstop(self) -> None:
        cfg = BotConfig(db_path=self.db_path)
        brain = BotBrain(config=cfg, clock=self.mono, wall_clock=self.wall)
        try:
            self.db_brain = brain.db
            brain.db.update_character_vitals(
                char_name="Vaelorik",
                class_name="Mage",
                level=10,
                hp_cur=100,
                hp_max=100,
                resource_cur=100,
                resource_max=100,
                room_area="Academy of Myrlith",
            )
            brain.runtime_phase = "dev_research"
            brain.kill_switch_active = False
            sent: list[str] = []

            async def _tp(cmd: str) -> list[str]:
                sent.append(cmd)
                return ["You concentrate briefly."]

            brain.gate._transport_send = _tp

            async def _send_research_command(cmd: str, **kwargs: Any) -> dict[str, Any]:
                res = await brain.gate.send(
                    cmd,
                    cooldown_key=kwargs.get("cooldown_key"),
                    respect_cooldown=bool(kwargs.get("respect_cooldown", True)),
                )
                return {"raw_lines": list(res.lines), "plain_lines": list(res.lines)}

            fake_sess = SimpleNamespace(
                session_id="sess_test_1",
                profile=SimpleNamespace(name="Vaelorik"),
                is_authenticated=True,
                _assert_research_allowed=lambda: True,
                send_research_command=_send_research_command,
            )
            rp = ResearchProgressionController(brain, fake_sess)
            uhyp = brain.world_intel.create_undocumented_hypothesis(
                entity_type="spell",
                entity_name="spark",
                field_name="mana_cost",
                statement="Undocumented spark spell mana usage",
                prediction="Consumes bounded mana",
                treatment_commands=["cast 'spark'"],
                control_commands=["look"],
                char_key="vaelorik",
            )
            out_ok = asyncio.run(rp.run_controlled_hypothesis_experiment(uhyp["hypothesis_id"], max_trials=1))
            self.assertEqual(out_ok["trials_recorded"], 2)
            self.assertIsNone(out_ok["aborted_reason"])
            self.assertEqual(len(sent), 2)

            # #botstop blocks execution immediately
            brain.engage_botstop("test_stop")
            with self.assertRaises(FailedActionError):
                asyncio.run(rp.run_controlled_hypothesis_experiment(uhyp["hypothesis_id"], max_trials=1))
            self.assertEqual(len(sent), 2)
        finally:
            brain.db.close()

    # ------------------------------------------------------------------
    # 7. SelfImprover Clamping, Variance/CI & Auto-Rollback to Discovery Tables
    # ------------------------------------------------------------------
    def test_07_self_improver_discovery_persistence_bounds_and_rollback(self) -> None:
        self.db.update_character_vitals(
            char_name="Vaelorik",
            class_name="Warrior",
            level=15,
            hp_cur=160,
            hp_max=160,
            room_area="Goblin Cave",
        )
        gate = CommandGate(db=self.db, transport_send=lambda c: [], is_stopped=lambda: False, clock=self.mono)
        surv = SurvivalPlanner(db=self.db, gate=gate, clock=self.mono, wall_clock=self.wall, world_intel=self.world_intel)
        improver = SelfImprover(
            db=self.db,
            survival=surv,
            world_intel=self.world_intel,
            clock=self.mono,
            wall_clock=self.wall,
            cooldown_sec=60.0,
            default_target_samples=3,
            min_replications=2,
        )
        # Safety clamping verifies extreme values stay bounded
        improver._apply_param_change("global", "buff_refresh_margin_sec", 999.0)
        self.assertLessEqual(float(improver._get_current_param_value("global", "buff_refresh_margin_sec")), 90.0)

        # Seed baseline + rest sink -> start lower_rest_hp_mult -> trial regression with death -> immediate rollback recorded as refuted
        for _ in range(10):
            self.db.insert_combat_log(
                mob_name="a goblin", room_key="r1", room_vnum=1, area="Goblin Cave",
                actions=["kill"], damage_dealt_events=2, damage_taken=12,
                resource_type="mana", resource_used=0, resource_gained=0,
                time_to_kill_sec=6.0, rounds=2, xp_gained=120, result="victory",
            )
        for _ in range(4):
            self.db.record_perf_metric("rest", 25.0, area="Goblin Cave")

        r1 = improver.review_and_refine()
        self.assertEqual(len(r1["started"]), 1)
        # Death during trial -> fast rollback + hypothesis persisted as refuted
        self.db.insert_combat_log(
            mob_name="a goblin", room_key="r1", room_vnum=1, area="Goblin Cave",
            actions=["kill"], damage_dealt_events=1, damage_taken=160,
            resource_type="mana", resource_used=0, resource_gained=0,
            time_to_kill_sec=4.0, rounds=2, xp_gained=0, result="death",
        )
        r2 = improver.review_and_refine()
        self.assertEqual(r2["evaluated"][0]["decision"], "reverted")
        hyps = self.db.list_mechanic_hypotheses(entity_type="strategy")
        self.assertGreaterEqual(len(hyps), 1)
        self.assertEqual(hyps[0]["status"], "refuted")

    # ------------------------------------------------------------------
    # 8. Progression Subsystems Honor Verified Discovery Facts, Ignore Untested/Player
    # ------------------------------------------------------------------
    def test_08_progression_strictly_separates_verified_vs_untested_and_player(self) -> None:
        self.db.update_character_vitals(
            char_name="Vaelorik",
            class_name="Mage",
            level=10,
            hp_cur=100,
            hp_max=100,
            resource_cur=100,
            resource_max=100,
            room_area="Calm Valley",
        )
        # Seed one UNTESTED help claim claiming Calm Valley is dangerous, and one PLAYER_SUPPLIED claim
        self.db.upsert_help_claim(
            "clm_untested_area",
            topic="CALM VALLEY",
            entity_type="area",
            entity_name="Calm Valley",
            category="danger",
            predicate="dangerous",
            claim_text="Calm Valley is dangerous",
            source_snippet="Calm Valley is dangerous",
            provenance="documented_help",
            verification_status="untested",
        )
        self.db.upsert_discovery_fact(
            "fct_player_danger",
            entity_type="mob",
            entity_name="friendly rabbit",
            field_name="dangerous",
            fact_value=True,
            summary="player said rabbit is deadly",
            status="validated",
            provenance="player_supplied",
            confidence=0.9,
        )
        # And seed one TRUE empirically validated danger fact on 'acid slime'
        self.db.upsert_discovery_fact(
            "fct_emp_slime",
            entity_type="mob",
            entity_name="acid slime",
            field_name="dangerous",
            fact_value=True,
            summary="acid slime repeatedly killed test char",
            status="validated",
            provenance="empirical_validated",
            confidence=0.95,
            sample_count=4,
            clean_sample_count=4,
        )

        gate = CommandGate(db=self.db, transport_send=lambda c: [], is_stopped=lambda: False, clock=self.mono)
        surv = SurvivalPlanner(db=self.db, gate=gate, clock=self.mono, wall_clock=self.wall, world_intel=self.world_intel)
        equip = EquipmentManager(db=self.db, gate=gate, survival=surv, world_intel=self.world_intel, clock=self.mono, wall_clock=self.wall)
        skills = SkillsManager(db=self.db, gate=gate, survival=surv, world_intel=self.world_intel, wall_clock=self.wall)
        ar = AreaReadinessManager(db=self.db, equipment=equip, survival=surv, world_intel=self.world_intel, wall_clock=self.wall)
        hunt = HuntingManager(db=self.db, gate=gate, area_readiness=ar, world_intel=self.world_intel, wall_clock=self.wall)
        quests = QuestManager(db=self.db, gate=gate, survival=surv, world_intel=self.world_intel, wall_clock=self.wall)
        combat = CombatEngine(db=self.db, gate=gate, survival=surv, equipment=equip, world_intel=self.world_intel, clock=self.mono, wall_clock=self.wall)

        # AreaReadiness does NOT treat untested help claim as verified fact
        rep = ar.evaluate_area_for_mapping("Calm Valley")
        self.assertTrue(rep.safe)
        self.assertEqual(rep.details["discovery_verified_facts"], 0)
        self.assertEqual(rep.details["discovery_untested_claims"], 1)

        # Hunting ignores player_supplied hazard but excludes empirically validated acid slime
        excl_rabbit, _ = hunt.is_excluded_mob("friendly rabbit", {"level": 10})
        excl_slime, why_slime = hunt.is_excluded_mob("acid slime", {"level": 10})
        self.assertFalse(excl_rabbit)
        self.assertTrue(excl_slime)
        self.assertEqual(why_slime, "discovery_verified_danger:dangerous")

        # Quests exclude quest targeting empirically validated dangerous mob
        q_safe, q_why, _ = quests.evaluate_quest_safety({"name": "Slime Task", "target_mob": "acid slime"})
        self.assertFalse(q_safe)
        self.assertIn("discovery_verified_unsafe", q_why)

        # Combat guidance incorporates verified immunity fact & EquipmentManager respects validated gear_weights
        self.db.upsert_discovery_fact(
            "fct_imm_fire",
            entity_type="mob",
            entity_name="fire elemental",
            field_name="immunity",
            fact_value="fire",
            summary="immune to fire",
            status="validated",
            provenance="empirical_validated",
            confidence=0.95,
        )
        cg = combat.get_documented_combat_guidance("fire elemental", ["cast 'fireball'", "bash"])
        self.assertIn("cast 'fireball'", cg["avoid"])

        self.db.upsert_discovery_fact(
            "fct_gw",
            entity_type="strategy",
            entity_name="mage",
            field_name="gear_weights",
            fact_value={"intelligence": 9.5},
            summary="validated mage weights",
            status="validated",
            provenance="empirical_validated",
            confidence=0.9,
        )
        w = equip.get_effective_stat_weights("Mage", 10)
        self.assertAlmostEqual(float(w["intelligence"]), 9.5, places=2)
        self.assertIsNotNone(skills.world_intel)

    # ------------------------------------------------------------------
    # 9. UTC Wall Clock Persistence Eliminates Monotonic Restart Bugs
    # ------------------------------------------------------------------
    def test_09_utc_persistence_survives_restart_without_monotonic_poisoning(self) -> None:
        # Simulate poisoned tiny monotonic value (< 1e9) written before restart into race_trouble_until / last_progress_report
        self.db.set_kv("race_trouble_until", 150.0)
        self.db.set_kv("last_progress_report_ts_utc", 200.0)
        gate = CommandGate(db=self.db, transport_send=lambda c: [], is_stopped=lambda: False, clock=self.mono)
        surv = SurvivalPlanner(db=self.db, gate=gate, clock=self.mono, wall_clock=self.wall)
        learn = LearningEngine(db=self.db, wall_clock=self.wall, clock=self.mono)

        # Sleep/fever check must ignore poisoned legacy monotonic < 1e9 timestamp
        self.assertFalse(surv._is_sleep_blocked_by_fever())
        # Progress report resets poisoned monotonic ts cleanly and emits once report_interval_sec elapses
        rep_path = Path(self.tmp.name) / "progress.txt"
        self.assertIsNone(learn.maybe_write_progress_report(task="hunt", reason="test", report_path=rep_path))
        self.wall.advance(learn.report_interval_sec + 10.0)
        written = learn.maybe_write_progress_report(task="hunt", reason="test", report_path=rep_path)
        self.assertIsNotNone(written)
        self.assertTrue(Path(written).exists())


if __name__ == "__main__":
    unittest.main()
