"""Tests for Part B: RunAnalyzer, Death-Cause Analysis, Tactical Tuning, OOC & Early In-Combat Heals, Buff/Debuff Hygiene, and Bounded Log Retention."""

from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from typing import Any, Optional

from dod_bot_pkg.bosses import BossEngine
from dod_bot_pkg.combat import CombatActionSpec, CombatEngine
from dod_bot_pkg.command_gate import CommandGate
from dod_bot_pkg.db import BotDatabase
from dod_bot_pkg.orchestrator import BotOrchestrator
from dod_bot_pkg.planner import PlannedTask
from dod_bot_pkg.run_analyzer import PERMANENT_TABLES, RunAnalyzer
from dod_bot_pkg.skills import SkillsManager
from dod_bot_pkg.survival import SurvivalPlanner


class FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, sec: float) -> None:
        self.now += sec


class TestRunAnalyzerAndTacticalTuning(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "test.db"
        self.db = BotDatabase(self.db_path)
        self.clock = FakeClock()
        self.analyzer = RunAnalyzer(db=self.db, clock=self.clock)

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def test_run_lifecycle_metrics_xp_gold_copper_kills_and_failure_rate(self) -> None:
        self.db.update_character_vitals(
            char_name="Ayla",
            class_name="Cleric",
            level=10,
            xp_cur=1000,
            gold=5,
            total_copper=520,
            room_area="Hobgoblin Keep",
        )
        run_id = self.analyzer.start_run("hunting", target="orc thief", area="Hobgoblin Keep")
        self.assertEqual(self.analyzer.active_run_id, run_id)

        # Simulate 1800 seconds (0.5 hour) of play: 3 kills, 450 XP, +300 copper (+3g), 4 cmds (1 failed)
        self.clock.advance(1800.0)
        for _ in range(3):
            self.db.insert_combat_log(
                mob_name="an orc thief",
                room_key="1608::Courtyard::Hobgoblin Keep",
                room_vnum=1608,
                area="Hobgoblin Keep",
                actions=["kill orc"],
                damage_dealt_events=4,
                damage_taken=12,
                resource_type="mana",
                resource_used=15,
                resource_gained=0,
                time_to_kill_sec=4.0,
                rounds=3,
                xp_gained=150,
                result="victory",
            )
        for idx in range(3):
            self.db.log_command_outcome("kill orc", ("kill",), "ok", response_excerpt=f"hit {idx}")
        self.db.log_command_outcome("cast 'missing'", ("cast",), "failed", error_detail="unknown_skill")

        self.analyzer.record_heal_cast(2)
        self.analyzer.record_consumable_used(1)
        self.analyzer.record_timeout(1)

        self.db.update_character_vitals(
            xp_cur=1450,
            gold=8,
            total_copper=820,
        )

        summary = self.analyzer.finish_run(outcome="completed")
        self.assertIsNotNone(summary)
        assert summary is not None
        self.assertIsNone(self.analyzer.active_run_id)
        self.assertEqual(summary["analyzed"], 1)
        self.assertEqual(summary["xp_gained"], 450)
        self.assertEqual(summary["gold_gained"], 3)
        self.assertEqual(summary["copper_gained"], 300)
        self.assertEqual(summary["kills"], 3)
        self.assertEqual(summary["heals_cast"], 2)
        self.assertEqual(summary["consumables_used"], 1)
        self.assertEqual(summary["timeouts"], 1)
        self.assertEqual(summary["commands_sent"], 4)
        self.assertEqual(summary["command_failures"], 1)
        self.assertAlmostEqual(summary["command_failure_rate"], 0.25, places=4)
        self.assertAlmostEqual(summary["xp_per_hour"], 900.0, places=1)
        self.assertAlmostEqual(summary["gold_per_hour"], 6.0, places=1)
        self.assertAlmostEqual(summary["copper_per_hour"], 600.0, places=1)
        self.assertAlmostEqual(summary["kills_per_hour"], 6.0, places=1)

    def test_death_analysis_classifications_and_override_escalation(self) -> None:
        r_keep = self.db.upsert_room(1707, "Guard Captain Quarters", "Hobgoblin Keep", visited=True)
        self.db.update_character_vitals(
            char_name="Dorn",
            class_name="Warrior",
            level=8,
            hp_cur=10,
            hp_max=100,
            resource_type="mana",
            resource_cur=50,
            resource_max=50,
            room_key=r_keep,
            room_vnum=1707,
            room_area="Hobgoblin Keep",
        )

        # 1. Burst oneshot -> sets mob:gorstal override & escalates on second death
        d1 = self.analyzer.analyze_death(
            mob_name="Gorstal",
            hp_before=90,
            hp_max=100,
            observed_burst=95,
            rounds=1,
            recent_lines=["Gorstal's slash annihilates you!"],
        )
        self.assertEqual(d1["primary_cause"], "burst_oneshot")
        self.assertEqual(d1["override_applied"], "mob:gorstal")
        self.assertTrue(d1["recommendations"])

        th1 = self.analyzer.get_tactical_thresholds(mob_name="Gorstal", area="Hobgoblin Keep")
        self.assertGreaterEqual(th1["heal_hp_pct"], 0.75)
        self.assertGreaterEqual(th1["flee_hp_pct"], 0.55)
        self.assertTrue(th1["pre_buff_required"])
        self.assertTrue(th1["require_full_hp_before_pull"])

        # Second burst death on Gorstal ratchets thresholds upward
        d2 = self.analyzer.analyze_death(
            mob_name="Gorstal",
            hp_before=90,
            hp_max=100,
            observed_burst=95,
            rounds=1,
        )
        self.assertGreater(d2["heal_hp_pct"], d1["heal_hp_pct"])
        self.assertGreater(d2["flee_hp_pct"], d1["flee_hp_pct"])

        # 2. Global + Area merge check (mob inherits max from global & area)
        self.db.upsert_tactical_override("global", heal_hp_pct=0.60, flee_hp_pct=0.40)
        self.db.upsert_tactical_override("area:Hobgoblin Keep", heal_hp_pct=0.66, pre_buff_required=True)
        merged_keep = self.analyzer.get_tactical_thresholds(mob_name="Orc Soldier", area="Hobgoblin Keep")
        self.assertAlmostEqual(merged_keep["heal_hp_pct"], 0.66, places=3)
        self.assertAlmostEqual(merged_keep["flee_hp_pct"], 0.40, places=3)
        self.assertTrue(merged_keep["pre_buff_required"])

        # 3. Flee failed or blocked
        d_flee = self.analyzer.analyze_death(
            mob_name="Ankheg",
            hp_max=100,
            observed_burst=20,
            rounds=4,
            recent_lines=["PANIC! You couldn't escape!"],
        )
        self.assertEqual(d_flee["primary_cause"], "flee_failed_or_blocked")

        # 4. Status DoT
        d_dot = self.analyzer.analyze_death(
            mob_name="Venomous Spider",
            hp_max=100,
            observed_burst=10,
            rounds=5,
            recent_lines=["You shiver and suffer from poison."],
        )
        self.assertEqual(d_dot["primary_cause"], "status_dot")

        # 5. Alignment zap does NOT pollute tactical thresholds
        d_zap = self.analyzer.analyze_death(
            mob_name="Shopkeeper",
            hp_max=100,
            observed_burst=10,
            rounds=2,
            recent_lines=["You are zapped by Holy Avenger and drop it."],
        )
        self.assertEqual(d_zap["primary_cause"], "alignment_zap")
        self.assertIsNone(d_zap["override_applied"])

        # 6. BP zero fatal (Vampire)
        self.db.update_character_vitals(class_name="Vampire", resource_type="bp", resource_cur=0)
        d_bp = self.analyzer.analyze_death(
            mob_name="Guard",
            hp_max=100,
            observed_burst=10,
            bp_at_death=0,
            rounds=3,
        )
        self.assertEqual(d_bp["primary_cause"], "bp_zero_fatal")

    def test_ooc_heal_casts_before_rest_and_skips_vampire(self) -> None:
        r1 = self.db.upsert_room(100, "Temple", "Midgaard", visited=True)
        self.db.upsert_skill("Cleric", "Spell", 5, "cure serious", 95)
        self.db.upsert_skill("Cleric", "Spell", 1, "cure light", 95)
        for sk_l, sk_n in ((5, "cure serious"), (1, "cure light")):
            self.db.upsert_character_skill(
                char_name="Ayla", class_name="Cleric", skill_type="Spell",
                skill_name=sk_n, unlocked_level=sk_l, current_pct=95, adept_pct=95, category="survival",
            )
        self.db.update_character_vitals(
            char_name="Ayla",
            class_name="Cleric",
            level=10,
            hp_cur=60,
            hp_max=120,
            resource_type="mana",
            resource_cur=80,
            resource_max=100,
            in_combat=0,
            room_key=r1,
            room_vnum=100,
            room_area="Midgaard",
        )

        sent: list[str] = []

        async def transport(cmd: str) -> list[str]:
            sent.append(cmd)
            if "cure serious" in cmd:
                return [
                    "You feel much better!",
                    "[110/120hp 65/100Mana 100/100mv Room: <#100> ] >",
                ]
            return ["You sit down and rest."]

        gate = CommandGate(self.db, transport, clock=self.clock)
        surv = SurvivalPlanner(self.db, gate, clock=self.clock, run_analyzer=self.analyzer)

        res = asyncio.run(surv.rest_for_next_fight())
        self.assertEqual(sent, ["cast 'cure serious'"])
        self.assertFalse(res["rested"])
        self.assertTrue(res.get("ooc_healed"))
        self.assertEqual(self.analyzer._heals_cast, 1)

        # Vampire must skip mana OOC healing completely
        self.db.update_character_vitals(
            char_name="Vlad",
            class_name="Vampire",
            level=10,
            hp_cur=50,
            hp_max=120,
            resource_type="bp",
            resource_cur=40,
            resource_max=80,
        )
        v_res = asyncio.run(surv.cast_best_out_of_combat_heal())
        self.assertFalse(v_res["healed"])
        self.assertEqual(v_res["reason"], "uses_blood_points")

    def test_early_in_combat_heal_and_death_buff_debuff_hygiene(self) -> None:
        r1 = self.db.upsert_room(200, "Arena", "Valen", visited=True)
        self.db.upsert_skill("Cleric", "Spell", 5, "cure serious", 95)
        self.db.upsert_skill("Cleric", "Spell", 9, "cure poison", 95)
        for sk_l, sk_n in ((5, "cure serious"), (9, "cure poison")):
            self.db.upsert_character_skill(
                char_name="Ayla", class_name="Cleric", skill_type="Spell",
                skill_name=sk_n, unlocked_level=sk_l, current_pct=95, adept_pct=95, category="survival",
            )
        self.db.update_character_vitals(
            char_name="Ayla",
            class_name="Cleric",
            level=15,
            hp_cur=100,
            hp_max=200,
            resource_type="mana",
            resource_cur=100,
            resource_max=100,
            in_combat=1,
            room_key=r1,
            room_vnum=200,
            room_area="Valen",
        )

        sent: list[str] = []

        async def transport(cmd: str) -> list[str]:
            sent.append(cmd)
            if "cure serious" in cmd:
                return ["<150/200hp 85/100m 100mv 0/1000 0 >[excellent]"]
            if "cure poison" in cmd:
                return ["A warm feeling runs through your body.", "<150/200hp 75/100m 100mv 0/1000 0 >[excellent]"]
            return ["Your mace bludgeons the cave bear."]

        gate = CommandGate(self.db, transport, clock=self.clock)
        surv = SurvivalPlanner(self.db, gate, clock=self.clock, run_analyzer=self.analyzer)
        skills = SkillsManager(self.db, gate, surv)
        bosses = BossEngine(self.db, gate, surv, skills=skills, clock=self.clock, run_analyzer=self.analyzer)
        combat = CombatEngine(self.db, gate, surv, bosses=bosses, clock=self.clock, run_analyzer=self.analyzer)

        # Default heal_hp_pct = 0.55; hp=100/200 (0.50) with max_burst=10 (flee_hp=0.35) triggers early heal!
        combat._ensure_fight("the cave bear", "bear")
        combat.active_fight.max_burst = 10
        dec = bosses.decide_survival_action(mob_name="the cave bear", fight_max_burst=10)
        self.assertEqual(dec["action"], "heal")
        self.assertAlmostEqual(dec["heal_hp_pct"], 0.55, places=2)

        step_heal = asyncio.run(combat.run_combat_step("bear", [CombatActionSpec("kill {target}", "kill")]))
        self.assertEqual(step_heal["outcome"], "healed")
        self.assertEqual(sent[-1], "cast 'cure serious'")

        # Raised tactical override heal_hp_pct=0.78 on cave bear triggers heal even at 150/200 (0.75)
        self.db.upsert_tactical_override("mob:the cave bear", heal_hp_pct=0.78)
        dec2 = bosses.decide_survival_action(mob_name="the cave bear", fight_max_burst=10)
        self.assertEqual(dec2["action"], "heal")
        self.assertAlmostEqual(dec2["heal_hp_pct"], 0.78, places=2)

        # Buff wear-off + Poison debuff tracking & automatic cure spell
        self.db.set_kv("active_buffs", ["sanctuary", "armor"])
        combat.feed_line("Your sanctuary spell wears off.")
        self.assertEqual(self.db.get_kv("active_buffs"), ["armor"])

        combat.feed_line("You shiver and suffer from poison.")
        self.assertIn("poison", self.db.get_kv("active_debuffs"))

        # Make HP safe above 0.78 so combat step runs cure_debuffs_if_possible
        self.db.update_character_vitals(hp_cur=195, hp_max=200)
        step_cure = asyncio.run(combat.run_combat_step("bear", [CombatActionSpec("kill {target}", "kill")]))
        self.assertEqual(step_cure["outcome"], "cured_debuff")
        self.assertEqual(sent[-1], "cast 'cure poison'")
        self.assertEqual(self.db.get_kv("active_debuffs"), [])

        # Death clears active_buffs & active_debuffs and automatically records death_analyses
        self.db.set_kv("active_buffs", ["armor", "bless"])
        self.db.set_kv("active_debuffs", ["blind"])
        combat.active_fight.max_burst = 120
        combat.feed_line("You have been KILLED!!")
        self.assertEqual(self.db.get_kv("active_buffs"), [])
        self.assertEqual(self.db.get_kv("active_debuffs"), [])
        analyses = self.db.get_death_analyses(limit=5)
        self.assertGreaterEqual(len(analyses), 1)
        self.assertEqual(analyses[0]["mob_name"], "the cave bear")

    def test_prune_transient_logs_preserves_permanent_and_unanalyzed_runs(self) -> None:
        # Permanent data that MUST survive pruning untouched
        self.db.upsert_help_topic("FLEE", 0, ["FLEE"], "FLEE", body_plain="Flee from combat")
        self.db.upsert_command_registry(command_name="score", help_verified=1)
        r1 = self.db.upsert_room(1, "Square", "Midgaard", visited=True)
        self.db.upsert_item(name="iron sword", keywords="sword", item_type="weapon")
        self.db.upsert_tactical_override("global", heal_hp_pct=0.60)
        self.db.insert_death_analysis(primary_cause="burst_oneshot", mob_name="Boss")

        # Insert 15 old transient rows before starting an unanalyzed run
        for i in range(15):
            self.db.log_raw_line(f"old raw {i}", f"old raw {i}", False, "unknown")
            self.db.log_command_outcome(f"look {i}", ("look",), "ok")
            self.db.log_combat_event("outgoing", f"hit {i}")
            self.db.record_perf_metric("kill", 1.0, detail={"i": i})
            self.db.insert_combat_log(
                mob_name=f"rat {i}",
                room_key=r1,
                room_vnum=1,
                area="Midgaard",
                actions=["kill rat"],
                damage_dealt_events=1,
                damage_taken=1,
                resource_type="mana",
                resource_used=0,
                resource_gained=0,
                time_to_kill_sec=1.0,
                rounds=1,
                xp_gained=10,
                result="victory",
            )
            self.db.insert_learning_snapshot(
                area="Midgaard",
                xp_per_hour=100.0 + i,
                deaths=0,
                waste_events=0,
                practice_pct_avg=50.0,
                gear_score=10.0,
                trend=1.0,
            )

        # Start active unanalyzed run -> its rows MUST be protected even if exceeding cap
        self.analyzer.start_run("hunting", target="orc")
        for j in range(6):
            self.db.log_raw_line(f"active raw {j}", f"active raw {j}", False, "unknown")
            self.db.log_command_outcome(f"kill {j}", ("kill",), "ok")

        self.analyzer.prune_transient_logs(
            caps={
                "raw_logs": 4,
                "command_log": 4,
                "combat_events": 4,
                "perf_metrics": 4,
                "combat_logs": 4,
                "learning_snapshots": 4,
            }
        )

        # Active run's 6 raw_logs must still ALL be present because analyzed = 0 protects raw_log_start_id
        raw_texts = [
            r["plain_text"]
            for r in self.db.conn.execute("SELECT plain_text FROM raw_logs").fetchall()
        ]
        for j in range(6):
            self.assertIn(f"active raw {j}", raw_texts)

        # Tables without active-run overlap should be bounded to cap=4
        for tbl in ("combat_events", "perf_metrics", "combat_logs", "learning_snapshots"):
            cnt = self.db.conn.execute(f"SELECT COUNT(*) AS c FROM {tbl}").fetchone()["c"]
            self.assertEqual(cnt, 4, f"Expected {tbl} pruned to cap=4, got {cnt}")

        # Permanent tables must NEVER lose data
        self.assertIsNotNone(self.db.get_help_topic_body("FLEE"))
        self.assertEqual(len(self.db.get_command_registry()), 1)
        self.assertIsNotNone(self.db.get_room(r1))
        self.assertIsNotNone(self.db.get_tactical_override("global"))
        self.assertEqual(len(self.db.get_death_analyses()), 1)
        self.assertIn("help_topics", PERMANENT_TABLES)
        self.assertIn("runs", PERMANENT_TABLES)
        self.assertIn("death_analyses", PERMANENT_TABLES)
        self.assertIn("tactical_overrides", PERMANENT_TABLES)
        self.assertIn("mob_encounters", PERMANENT_TABLES)

    def test_orchestrator_wiring_runs_prebuff_ooc_heal_and_stop_pruning(self) -> None:
        r1 = self.db.upsert_room(1707, "Quarters", "Hobgoblin Keep", visited=True)
        self.db.upsert_skill("Cleric", "Spell", 5, "cure serious", 95)
        self.db.upsert_skill("Cleric", "Spell", 3, "bless", 95)
        self.db.upsert_character_skill(
            char_name="Ayla", class_name="Cleric", skill_type="Spell",
            skill_name="cure serious", unlocked_level=5, current_pct=95, adept_pct=95, category="survival",
        )
        self.db.upsert_character_skill(
            char_name="Ayla", class_name="Cleric", skill_type="Spell",
            skill_name="bless", unlocked_level=3, current_pct=95, adept_pct=95, category="combat",
        )
        self.db.upsert_tactical_override(
            "mob:gorstal",
            heal_hp_pct=0.75,
            flee_hp_pct=0.55,
            pre_buff_required=True,
            require_full_hp_before_pull=True,
        )
        self.db.update_character_vitals(
            char_name="Ayla",
            class_name="Cleric",
            level=10,
            hp_cur=140,
            hp_max=200,
            resource_type="mana",
            resource_cur=90,
            resource_max=100,
            in_combat=0,
            room_key=r1,
            room_vnum=1707,
            room_area="Hobgoblin Keep",
        )

        sent: list[str] = []

        async def transport(cmd: str) -> list[str]:
            sent.append(cmd)
            if "cure serious" in cmd:
                return ["You feel better!", "<200/200hp 75/100m 100mv 0/1000 0 >"]
            if "bless" in cmd:
                return ["You feel righteous.", "<200/200hp 65/100m 100mv 0/1000 0 >"]
            if cmd.startswith("consider"):
                return ["Gorstal is an easy match."]
            if cmd.startswith("kill"):
                return [
                    "Gorstal is DEAD!!",
                    "You receive 220 experience points.",
                    "<200/200hp 65/100m 100mv 220/1000 0 >",
                ]
            return []

        gate = CommandGate(self.db, transport, clock=self.clock)
        surv = SurvivalPlanner(self.db, gate, clock=self.clock, run_analyzer=self.analyzer)
        skills = SkillsManager(self.db, gate, surv)
        bosses = BossEngine(self.db, gate, surv, skills=skills, clock=self.clock, run_analyzer=self.analyzer)
        combat = CombatEngine(self.db, gate, surv, bosses=bosses, clock=self.clock, run_analyzer=self.analyzer)

        class _StubPlanner:
            def plan_next_task(self, state: dict[str, Any]) -> PlannedTask:
                return PlannedTask(
                    task_type="hunting",
                    category="hunting",
                    reason="Hunt Gorstal",
                    target="gorstal",
                    metadata={"action": "combat"},
                )

        class _StubMapper:
            async def sync_current_room(self, current_area: Optional[str] = None) -> None:
                return None

            async def explore(self, max_steps: int = 1) -> int:
                return 0

        class _StubEquip:
            def has_sufficient_item_data(self) -> bool:
                return True

        orch = BotOrchestrator(
            db=self.db,
            gate=gate,
            survival=surv,
            combat=combat,
            skills=skills,
            equipment=_StubEquip(),
            mapper=_StubMapper(),
            catalogue=combat.catalogue,
            planner=_StubPlanner(),
            bosses=bosses,
            run_analyzer=self.analyzer,
            clock=self.clock,
        )
        orch.start("#botstart")
        step = asyncio.run(orch.step_once())
        self.assertTrue(step["executed"])
        # Because require_full_hp_before_pull + pre_buff_required were tuned for mob:gorstal,
        # OOC heal + pre-buff ran BEFORE pulling gorstal
        self.assertIn("cast 'cure serious'", sent)
        self.assertIn("cast 'bless'", sent)
        self.assertIsNotNone(self.analyzer.active_run_id)

        self.clock.advance(60.0)
        orch.stop("#botstop")
        self.assertIsNone(self.analyzer.active_run_id)
        runs = self.db.get_recent_runs(limit=5)
        self.assertEqual(len(runs), 1)
        self.assertEqual(runs[0]["analyzed"], 1)
        self.assertEqual(runs[0]["kills"], 1)

    def test_analyze_death_missing_hp_max_stored_as_none_without_100_fallback(self) -> None:
        self.db.conn.execute(
            "UPDATE character_state SET hp_cur = 0, hp_max = NULL WHERE id = 1"
        )
        self.db.conn.commit()
        res_unknown = self.analyzer.analyze_death(
            mob_name="Shadow Knight",
            hp_before=None,
            hp_max=None,
            observed_burst=60,
            expected_burst=60,
            rounds=1,
        )
        row_unknown = self.db.get_death_analyses(limit=1)[0]
        self.assertIsNone(row_unknown["hp_max"])
        self.assertNotEqual(res_unknown["primary_cause"], "burst_oneshot")

        # Verified hp_max=100 preserves normal burst_oneshot detection (60 >= 45)
        res_known = self.analyzer.analyze_death(
            mob_name="Shadow Knight",
            hp_before=100,
            hp_max=100,
            observed_burst=60,
            expected_burst=60,
            rounds=1,
        )
        row_known = self.db.get_death_analyses(limit=1)[0]
        self.assertEqual(row_known["hp_max"], 100)
        self.assertEqual(res_known["primary_cause"], "burst_oneshot")


    def test_run_finish_does_not_mix_metrics_after_character_or_class_switch(self) -> None:
        self.db.update_character_vitals(
            char_name="Ayla", class_name="Cleric", level=10, xp_cur=1000,
            gold=5, total_copper=500,
        )
        run_id = self.analyzer.start_run("hunting", target="an orc thief")
        self.db.insert_combat_log(
            mob_name="an orc thief", room_key=None, room_vnum=None, area="Vale",
            actions=["bash"], damage_dealt_events=1, damage_taken=5,
            resource_type="mana", resource_used=2, resource_gained=0,
            time_to_kill_sec=4.0, rounds=2, xp_gained=150, result="victory",
        )

        self.db.update_character_vitals(
            char_name="Beryl", class_name="Warrior", level=20, xp_cur=9000,
            gold=50, total_copper=5000,
        )
        self.db.insert_combat_log(
            mob_name="a red dragon", room_key=None, room_vnum=None, area="Vale",
            actions=["slash"], damage_dealt_events=1, damage_taken=900,
            resource_type="rage", resource_used=2, resource_gained=0,
            time_to_kill_sec=1.0, rounds=1, xp_gained=9000, result="death",
        )

        finished = self.analyzer.finish_run()
        self.assertIsNotNone(finished)
        self.assertEqual(finished["id"], run_id)
        self.assertEqual(finished["outcome"], "identity_changed")
        self.assertEqual(finished["xp_gained"], 0)
        self.assertEqual(finished["kills"], 0)
        self.assertEqual(finished["deaths"], 0)
        mismatch_summary = json.loads(finished["summary_json"])
        self.assertEqual(mismatch_summary["identity_mismatch"]["current_character"], "beryl")

    def test_death_analysis_ignores_other_characters_recent_logs_and_encounters(self) -> None:
        self.db.update_character_vitals(
            char_name="Beryl", class_name="Warrior", level=20,
            hp_cur=100, hp_max=100, room_area="Vale",
        )
        self.analyzer.start_run("hunting", target="a red dragon")
        self.db.record_mob_encounter(
            mob_name="a red dragon", outcome="death", rounds=1,
            damage_taken=95, max_burst=95, clean_damage_taken=95,
            clean_max_burst=95, measurement_confidence="clean",
        )
        self.db.conn.execute(
            """INSERT INTO raw_logs (ts, raw_ansi, plain_text, is_prompt, parsed_kind)
               VALUES (?, '', 'You fail to flee.', 0, 'combat')""",
            ("2026-12-31T00:00:00+00:00",),
        )
        self.db.conn.execute(
            """INSERT INTO command_log
               (ts, command, fingerprint_json, outcome, response_excerpt, cooldown_seconds, error_detail)
               VALUES (?, 'flee', '{}', 'failed', 'cannot flee', 0, NULL)""",
            ("2026-12-31T00:00:00+00:00",),
        )
        self.db.conn.execute(
            """INSERT INTO combat_events
               (ts, event_type, actor, target, verb, message_plain, room_vnum)
               VALUES (?, 'incoming', 'an orc', 'you', 'hits', 'an orc hits you', 100)""",
            ("2026-12-31T00:00:00+00:00",),
        )
        self.db.conn.execute(
            """INSERT INTO combat_events
               (ts, event_type, actor, target, verb, message_plain, room_vnum)
               VALUES (?, 'incoming', 'a goblin', 'you', 'hits', 'a goblin hits you', 100)""",
            ("2026-12-31T00:00:00+00:00",),
        )
        self.db.conn.commit()

        # Starting a run for another class closes the old run without borrowing
        # its telemetry; the new run begins after all of Beryl's old records.
        self.db.update_character_vitals(
            char_name="Ayla", class_name="Cleric", level=10,
            hp_cur=80, hp_max=100, room_area="Vale",
        )
        self.analyzer.start_run("hunting", target="an orc thief")
        analysis = self.analyzer.analyze_death(hp_before=80, hp_max=100)
        self.assertEqual(analysis["primary_cause"], "missed_heal_window")
        self.assertIsNone(analysis["evidence"]["encounter_id"])
        self.assertFalse(analysis["evidence"]["flee_cmd_failed"])
        self.assertFalse(analysis["evidence"]["flee_text_failed"])
        self.assertEqual(analysis["evidence"]["incoming_actors"], [])


    def test_death_analyses_and_mastery_snapshots_are_character_scoped(self) -> None:
        self.db.update_character_vitals(char_name="Ayla", class_name="Cleric", level=10)
        self.db.insert_death_analysis(
            char_name="Ayla", class_name="Cleric", level=10,
            mob_name="an orc thief", primary_cause="missed_heal_window",
        )
        self.db.insert_mastery_snapshot({"char_name": "Ayla", "level": 10, "overall_mastery_pct": 12.0})

        self.db.update_character_vitals(char_name="Beryl", class_name="Warrior", level=20)
        self.db.insert_death_analysis(
            char_name="Beryl", class_name="Warrior", level=20,
            mob_name="a red dragon", primary_cause="burst_oneshot",
        )
        self.db.insert_mastery_snapshot({"char_name": "Beryl", "level": 20, "overall_mastery_pct": 50.0})

        self.db.update_character_vitals(char_name="Ayla", class_name="Cleric", level=10)
        self.assertEqual(
            [row["mob_name"] for row in self.db.get_death_analyses()],
            ["an orc thief"],
        )
        self.assertEqual(
            [row["char_name"] for row in self.db.get_mastery_snapshots()],
            ["Ayla"],
        )
        self.db.update_character_vitals(char_name=None, class_name=None, level=None)
        self.assertEqual(self.db.get_death_analyses(), [])
        self.assertEqual(self.db.get_mastery_snapshots(), [])


    def test_rest_threshold_ignores_other_characters_combat_costs(self) -> None:
        self.db.update_character_vitals(
            char_name="Beryl", class_name="Warrior", level=50,
            hp_cur=100, hp_max=100, mv_cur=100, mv_max=100,
            resource_type="rage", resource_cur=100, resource_max=100,
            room_area="Vale",
        )
        self.db.record_mob_encounter(
            mob_name="a red dragon", outcome="victory", area="Vale",
            player_level=50, player_max_hp=100, rounds=4,
            damage_taken=95, max_burst=95, clean_damage_taken=95,
            clean_max_burst=95, measurement_confidence="clean",
        )
        self.db.insert_combat_log(
            mob_name="a red dragon", room_key=None, room_vnum=None, area="Vale",
            actions=["slash"], damage_dealt_events=1, damage_taken=95,
            resource_type="rage", resource_used=90, resource_gained=0,
            time_to_kill_sec=5.0, rounds=4, xp_gained=500, result="victory",
        )

        self.db.update_character_vitals(
            char_name="Ayla", class_name="Cleric", level=10,
            hp_cur=120, hp_max=180, mv_cur=120, mv_max=120,
            resource_type="mana", resource_cur=150, resource_max=150,
            room_area="Vale",
        )
        async def noop(_cmd: str) -> list[str]:
            return []
        gate = CommandGate(self.db, noop, clock=self.clock)
        survival = SurvivalPlanner(self.db, gate, clock=self.clock, run_analyzer=self.analyzer)

        target_result = survival.compute_rest_threshold("a red dragon")
        area_result = survival.compute_rest_threshold()
        self.assertFalse(target_result["needs_rest"])
        self.assertFalse(area_result["needs_rest"])
        self.assertEqual(target_result["target_hp"], 99)
        self.assertEqual(area_result["target_hp"], 99)


if __name__ == "__main__":
    unittest.main()
