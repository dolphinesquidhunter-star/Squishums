"""Tests for Feature Set B: Prompt Auto-Setup, %S Combat Style Optimization, Lv 1->100 Hunting Graduation, Multi-Step Quest Resume & Death-Tuned Combat."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from typing import Any

from dod_bot_pkg.area_readiness import AreaReadinessManager
from dod_bot_pkg.bosses import BossEngine
from dod_bot_pkg.brain import BotBrain
from dod_bot_pkg.combat import CombatActionSpec, CombatEngine
from dod_bot_pkg.command_gate import CommandGate
from dod_bot_pkg.config import BotConfig
from dod_bot_pkg.db import BotDatabase
from dod_bot_pkg.equipment import EquipmentManager
from dod_bot_pkg.hunting import HuntingManager
from dod_bot_pkg.learning import LearningEngine
from dod_bot_pkg.mapper import WorldMapper
from dod_bot_pkg.orchestrator import BotOrchestrator
from dod_bot_pkg.parser import StreamParser
from dod_bot_pkg.planner import TaskPlanner
from dod_bot_pkg.prompt_manager import (
    BOT_MORTAL_FPROMPT,
    BOT_MORTAL_PROMPT,
    PromptManager,
)
from dod_bot_pkg.quest_catalog import normalize_riddle_text
from dod_bot_pkg.quests import QuestManager
from dod_bot_pkg.run_analyzer import RunAnalyzer
from dod_bot_pkg.skills import SkillsManager
from dod_bot_pkg.survival import SurvivalPlanner


class FakeClock:
    def __init__(self, start: float = 2000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, sec: float) -> None:
        self.now += sec


class TestPromptAutoSetupAndCombatStyles(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = BotDatabase(Path(self.tmp.name) / "test.db")
        self.clock = FakeClock()

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    async def test_verify_and_enable_bot_prompts_includes_r_for_mortals_and_falls_back_if_unresolved(self) -> None:
        self.db.update_character_vitals(
            char_name="Kael",
            class_name="Warrior",
            level=5,
            hp_cur=90,
            hp_max=90,
            mv_cur=80,
            mv_max=80,
            prompt_verified=0,
        )
        sent: list[str] = []
        responses: dict[str, list[str]] = {
            "help prompt": [
                "Syntax: prompt <string>",
                "%h/%H hit points  %m/%M mana  %b/%B blood  %v/%V move",
                "%a alignment  %x/%X xp  %d day/night  %c enemy condition",
                "%S fighting style  %A stealth/affects flags",
                "%r room vnum (immortal only)",
            ],
            "prompt": ["Current prompt is: '<%hhp %mm %vmv>'"],
            "fprompt": ["Current fprompt is: '<%hhp %c>'"],
        }

        async def transport(cmd: str) -> list[str]:
            sent.append(cmd)
            if cmd.startswith("prompt [BOT|"):
                return [
                    "Ok.",
                    "[BOT|90/90hp 40/40m 0/0bp 80/80mv 250 120/500 day Room:<#1730> Style:standard Flags:none] >",
                ]
            if cmd.startswith("fprompt <BOTF|"):
                return ["Ok."]
            return list(responses.get(cmd, ["Ok."]))

        gate = CommandGate(self.db, transport, clock=self.clock)
        pm = PromptManager(self.db, gate)

        ok = await pm.verify_and_enable_bot_prompts(char_level=5)
        self.assertTrue(ok)
        st = self.db.get_character_state()
        self.assertEqual(st["prompt_verified"], 1)
        self.assertEqual(st["prompt_has_vnum"], 1)
        self.assertEqual(st["room_vnum"], 1730)
        self.assertTrue(self.db.get_kv("bot_prompt_r_verified"))
        self.assertEqual(st["prompt_original"], "<%hhp %mm %vmv>")
        self.assertEqual(st["fprompt_original"], "<%hhp %c>")

        prompt_cmds = [c for c in sent if c.startswith("prompt ")]
        fprompt_cmds = [c for c in sent if c.startswith("fprompt ")]
        self.assertEqual(len(prompt_cmds), 1)
        self.assertEqual(len(fprompt_cmds), 1)
        self.assertIn("Room:<#%r>", prompt_cmds[0])
        self.assertIn("%S", prompt_cmds[0])
        self.assertIn("%A", prompt_cmds[0])
        self.assertIn("Room:<#%r>", fprompt_cmds[0])
        self.assertIn("Opp:%c", fprompt_cmds[0])

        # Verify automatic fallback when mock server echoes unresolved %r literally
        with tempfile.TemporaryDirectory() as fb_tmp:
            fb_db = BotDatabase(Path(fb_tmp) / "fb.db")
            try:
                fb_db.update_character_vitals(char_name="Mora", level=5, prompt_verified=0)
                fb_sent: list[str] = []

                async def fb_transport(cmd: str) -> list[str]:
                    fb_sent.append(cmd)
                    if cmd == "help prompt":
                        return responses["help prompt"]
                    if cmd == "prompt":
                        return ["Current prompt is: '<%hhp>'"]
                    if cmd == "fprompt":
                        return ["Current fprompt is: '<%hhp %c>'"]
                    if cmd.startswith("prompt ") and "%r" in cmd:
                        return ["Ok.", "[BOT|50/50hp 20/20m 0/0bp 80/80mv 0 10/100 day Room:<#%r> Style:standard Flags:none] >"]
                    return ["Ok."]

                fb_gate = CommandGate(fb_db, fb_transport, clock=self.clock)
                fb_pm = PromptManager(fb_db, fb_gate)
                ok_fb = await fb_pm.verify_and_enable_bot_prompts(char_level=5)
                self.assertTrue(ok_fb)
                fb_st = fb_db.get_character_state()
                self.assertEqual(fb_st["prompt_verified"], 1)
                self.assertEqual(int(fb_st.get("prompt_has_vnum") or 0), 0)
                self.assertFalse(fb_db.get_kv("bot_prompt_r_verified"))
                fb_prompts = [c for c in fb_sent if c.startswith("prompt ")]
                self.assertEqual(len(fb_prompts), 2)
                self.assertIn("%r", fb_prompts[0])
                self.assertNotIn("%r", fb_prompts[1])
            finally:
                fb_db.close()

        # Verify StreamParser & BotBrain update combat_style/stealth_flags and preserve Room:<#vnum> or non-%r prompts
        parser = StreamParser()
        mortal_line = "[BOT|85/90hp 40/40mana 0/0bp 80/80mv 250 120/500 day Style:aggressive Flags:HS] >"
        evts = parser.feed_line(mortal_line, is_prompt_hint=True)
        self.assertEqual(len(evts), 1)
        self.assertEqual(evts[0].data["combat_style"], "aggressive")
        self.assertEqual(evts[0].data["stealth_flags"], "HS")
        self.assertNotIn("room_vnum", evts[0].data)

        surv = SurvivalPlanner(self.db, gate, clock=self.clock)
        combat = CombatEngine(self.db, gate, surv, clock=self.clock)
        self.db.update_character_vitals(prompt_has_vnum=0)
        combat.feed_line(mortal_line, is_prompt_hint=True)
        st2 = self.db.get_character_state()
        self.assertEqual(st2["combat_style"], "aggressive")
        self.assertEqual(st2["stealth_flags"], "HS")
        self.assertEqual(int(st2.get("prompt_has_vnum") or 0), 0)

        # Verify BotBrain.process_parsed_event handles combat_style & stealth_flags without overwriting prompt_has_vnum
        cfg = BotConfig(db_path=Path(self.tmp.name) / "brain.db")
        brain = BotBrain(cfg, clock=self.clock)
        try:
            brain.db.update_character_vitals(prompt_has_vnum=0)
            brain.process_parsed_event(evts[0])
            bst = brain.db.get_character_state()
            self.assertEqual(bst["combat_style"], "aggressive")
            self.assertEqual(bst["stealth_flags"], "HS")
            self.assertEqual(int(bst.get("prompt_has_vnum") or 0), 0)
        finally:
            brain.db.close()

        # Verify legacy seeded mortal_prompt_tokens row is upgraded on DB init
        legacy_path = Path(self.tmp.name) / "legacy_prompt_lesson.db"
        ldb = BotDatabase(legacy_path)
        ldb.conn.execute(
            "UPDATE process_lessons SET action_json = ? WHERE lesson_key = 'mortal_prompt_tokens'",
            ('{"action": "omit_immortal_only", "omit": "%r"}',),
        )
        ldb.conn.commit()
        ldb.close()
        reopened = BotDatabase(legacy_path)
        try:
            row = reopened.conn.execute(
                "SELECT action_json FROM process_lessons WHERE lesson_key = 'mortal_prompt_tokens'"
            ).fetchone()
            self.assertIsNotNone(row)
            self.assertIn("enable_r_and_verify_live_echo", row["action_json"])
            self.assertNotIn("omit_immortal_only", row["action_json"])
        finally:
            reopened.close()

    async def test_planner_and_orchestrator_use_short_combat_keyword_never_full_name_or_mob(self) -> None:
        r_keep = self.db.upsert_room(1608, "Outer Courtyard", "Hobgoblin Keep", visited=True)
        self.db.update_character_vitals(
            char_name="Kael",
            class_name="Warrior",
            level=15,
            hp_cur=200,
            hp_max=200,
            mv_cur=100,
            mv_max=100,
            resource_type="mana",
            resource_cur=100,
            resource_max=100,
            room_vnum=1608,
            room_key=r_keep,
            room_area="Hobgoblin Keep",
            in_combat=1,
            practice_points=0,
        )
        self.db.set_kv("active_hunt_target", "an orc thief")
        self.db.set_kv("active_hunt_keyword", "thief")

        sent: list[str] = []

        async def transport(cmd: str) -> list[str]:
            sent.append(cmd)
            return ["Ok."]

        gate = CommandGate(self.db, transport, clock=self.clock)
        surv = SurvivalPlanner(self.db, gate, clock=self.clock)
        combat = CombatEngine(self.db, gate, surv, clock=self.clock)
        skills = SkillsManager(self.db, gate, surv)
        equip = EquipmentManager(self.db, gate, surv)
        planner = TaskPlanner(self.db, surv, combat, skills, equip)

        # In-combat plan must pass short keyword 'thief', NEVER 'an orc thief' or 'mob'
        plan = planner.plan_next_task(self.db.get_character_state())
        self.assertEqual(plan.task_type, "hunting")
        self.assertEqual(plan.target, "thief")

        # When combat.active_fight has target_keyword, prefer it even if KV is stale/empty
        combat._ensure_fight("a hobgoblin sentry", "sentry")
        self.db.set_kv("active_hunt_keyword", None)
        plan2 = planner.plan_next_task(self.db.get_character_state())
        self.assertEqual(plan2.target, "sentry")

        # Even if neither active_fight nor active_hunt_keyword is set, never fall back to 'mob'
        combat.active_fight = None
        self.db.set_kv("active_hunt_target", None)
        plan3 = planner.plan_next_task(self.db.get_character_state())
        self.assertNotEqual(plan3.target, "mob")
        self.assertIsNone(plan3.target)

        # Orchestrator also resolves short keyword and calls run_combat_step with 'thief'
        recorded_targets: list[str] = []

        class RecordingCombat:
            hunger_pending = False
            thirst_pending = False
            active_fight = None
            last_victory_info = None

            async def run_combat_step(self, target_keyword: str, actions: Any) -> dict[str, Any]:
                recorded_targets.append(target_keyword)
                return {"action": "kill", "outcome": "ok"}

        self.db.set_kv("active_hunt_target", "an orc thief")
        self.db.set_kv("active_hunt_keyword", "thief")
        mapper = WorldMapper(self.db, gate, mirror_to_mudlet=False, clock=self.clock)
        orch = BotOrchestrator(
            db=self.db,
            gate=gate,
            survival=surv,
            combat=RecordingCombat(),
            skills=skills,
            equipment=equip,
            mapper=mapper,
            catalogue=combat.catalogue,
            planner=planner,
            clock=self.clock,
        )
        orch.start("#botstart")
        await orch.step_once()
        self.assertEqual(recorded_targets, ["thief"])
        self.assertNotIn("an orc thief", recorded_targets)
        self.assertNotIn("mob", recorded_targets)

    async def test_help_style_gated_combat_style_switching_and_death_tuning_in_orchestrator(self) -> None:
        self.db.update_character_vitals(
            char_name="Kael",
            class_name="Warrior",
            level=15,
            hp_cur=200,
            hp_max=200,
            mv_cur=100,
            mv_max=100,
            resource_type="mana",
            resource_cur=100,
            resource_max=100,
            combat_style="standard",
        )
        self.db.upsert_skill("Warrior", "Skill", 10, "aggressive style", 85)
        self.db.upsert_skill("Warrior", "Skill", 10, "defensive style", 85)
        self.db.upsert_skill("Warrior", "Skill", 20, "evasive style", 80)
        for sk_l, sk_n, pct in (
            (10, "aggressive style", 85),
            (10, "defensive style", 85),
            (20, "evasive style", 80),
        ):
            self.db.upsert_character_skill(
                char_name="Kael", class_name="Warrior", skill_type="Skill",
                skill_name=sk_n, unlocked_level=sk_l, current_pct=pct, adept_pct=pct, category="combat",
            )

        sent: list[str] = []

        async def transport(cmd: str) -> list[str]:
            sent.append(cmd)
            if cmd == "help style":
                return [
                    "Syntax: style <standard | aggressive | defensive | evasive>",
                    "Aggressive - deal more damage at lower defense.",
                    "Defensive - reduce incoming damage.",
                    "Evasive - maximize dodging.",
                ]
            if cmd.startswith("style "):
                st_name = cmd.split(None, 1)[1].strip().lower()
                return [f"You switch to {st_name} style."]
            if cmd in ("kill wolf", "kill dire wolf"):
                return [
                    "Your slash hits a dire wolf.",
                    "a dire wolf is DEAD!!",
                    "You receive 300 experience points.",
                ]
            return ["Ok."]

        gate = CommandGate(self.db, transport, clock=self.clock)
        analyzer = RunAnalyzer(self.db, clock=self.clock)
        surv = SurvivalPlanner(self.db, gate, clock=self.clock, run_analyzer=analyzer)
        combat = CombatEngine(self.db, gate, surv, clock=self.clock, run_analyzer=analyzer)

        await combat.ensure_style_help_loaded()
        verified = combat.get_verified_combat_styles()
        # evasive style is Lv20, char is Lv15 -> excluded
        self.assertIn("standard", verified)
        self.assertIn("aggressive", verified)
        self.assertIn("defensive", verified)
        self.assertNotIn("evasive", verified)

        # Unverified fake style is refused before sending any command
        bad_res = await combat.set_combat_style("berserk_fake")
        self.assertFalse(bad_res["changed"])
        self.assertEqual(bad_res["reason"], "style_not_verified_or_unlocked")
        self.assertNotIn("style berserk_fake", sent)

        # Simulate a burst_oneshot death vs dire wolf -> RunAnalyzer tunes defensive/flee/full_hp overrides
        r_forest = self.db.upsert_room(500, "Dark Glade", "Dark Forest", visited=True)
        self.db.update_character_vitals(room_vnum=500, room_key=r_forest, room_area="Dark Forest")
        da = analyzer.analyze_death(
            mob_name="dire wolf",
            room_key=r_forest,
            room_vnum=500,
            area="Dark Forest",
            hp_before=95,
            hp_max=200,
            observed_burst=140,
            recent_lines=["dire wolf's bite OBLITERATES you!", "You have been KILLED!!"],
        )
        self.assertEqual(da["primary_cause"], "burst_oneshot")

        # Drop HP slightly (160/200) and verify BotOrchestrator casts OOC heal + switches to defensive style before pull
        self.db.upsert_skill("Warrior", "Spell", 1, "cure light", 90)
        self.db.upsert_character_skill(
            char_name="Kael", class_name="Warrior", skill_type="Spell",
            skill_name="cure light", unlocked_level=1, current_pct=90, adept_pct=90, category="survival",
        )
        self.db.update_character_vitals(hp_cur=160, hp_max=200, in_combat=0, practice_points=0)
        self.db.set_kv("active_hunt_target", "dire wolf")

        skills = SkillsManager(self.db, gate, surv)
        equip = EquipmentManager(self.db, gate, surv)
        mapper = WorldMapper(self.db, gate, mirror_to_mudlet=False, clock=self.clock)
        planner = TaskPlanner(self.db, surv, combat, skills, equip)
        orch = BotOrchestrator(
            db=self.db,
            gate=gate,
            survival=surv,
            combat=combat,
            skills=skills,
            equipment=equip,
            mapper=mapper,
            catalogue=combat.catalogue,
            planner=planner,
            run_analyzer=analyzer,
            clock=self.clock,
        )
        orch.start("test")
        step_res = await orch.step_once()
        self.assertTrue(step_res["executed"])
        self.assertIn("style defensive", sent)
        self.assertIn("cast 'cure light'", sent)
        self.assertIn("kill dire wolf", sent)


class TestLv1To100AutonomousHuntingGraduation(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = BotDatabase(Path(self.tmp.name) / "test.db")
        self.clock = FakeClock()

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    async def test_lv1_to_lv100_zone_graduation_and_safe_target_selection(self) -> None:
        # Areas spanning Lv 1..100 connected via verified exits
        self.db.upsert_area("Hobgoblin Keep", "Hobgoblin Keep 1-10", rec_min_level=1, rec_max_level=10, avg_mob_level=5)
        self.db.upsert_area("Misty Woods", "Misty Woods 11-28", rec_min_level=11, rec_max_level=28, avg_mob_level=18)
        self.db.upsert_area("Dragon Spire", "Dragon Spire 30-65", rec_min_level=30, rec_max_level=65, avg_mob_level=45)
        self.db.upsert_area("Astral Citadel", "Astral Citadel 70-100", rec_min_level=70, rec_max_level=100, avg_mob_level=85)

        r_keep = self.db.upsert_room(1608, "Outer Courtyard", "Hobgoblin Keep", visited=True)
        r_woods = self.db.upsert_room(3100, "Misty Trail", "Misty Woods", visited=True)
        r_spire = self.db.upsert_room(5100, "Spire Steps", "Dragon Spire", visited=True)
        r_astral = self.db.upsert_room(8100, "Star Bridge", "Astral Citadel", visited=True)

        self.db.upsert_room_exit(r_keep, "north", to_room_key=r_woods, to_vnum=3100, verified=True)
        self.db.upsert_room_exit(r_woods, "south", to_room_key=r_keep, to_vnum=1608, verified=True)
        self.db.upsert_room_exit(r_woods, "east", to_room_key=r_spire, to_vnum=5100, verified=True)
        self.db.upsert_room_exit(r_spire, "west", to_room_key=r_woods, to_vnum=3100, verified=True)
        self.db.upsert_room_exit(r_spire, "up", to_room_key=r_astral, to_vnum=8100, verified=True)
        self.db.upsert_room_exit(r_astral, "down", to_room_key=r_spire, to_vnum=5100, verified=True)

        self.db.record_mob_spawn("an orc thief", r_keep, 1608, "Hobgoblin Keep")
        self.db.record_mob_spawn("a forest prowler", r_woods, 3100, "Misty Woods")
        self.db.record_mob_spawn("a drake sentry", r_spire, 5100, "Dragon Spire")
        self.db.record_mob_spawn("an astral knight", r_astral, 8100, "Astral Citadel")

        # XP baselines + kill history show better XP/min as zones graduate
        self.db.record_kill("an orc thief", r_keep, 1608, "Hobgoblin Keep", 60, time_to_kill_sec=5.0)
        self.db.record_kill("a forest prowler", r_woods, 3100, "Misty Woods", 350, time_to_kill_sec=5.0)
        self.db.record_kill("a drake sentry", r_spire, 5100, "Dragon Spire", 1400, time_to_kill_sec=6.0)
        self.db.record_kill("an astral knight", r_astral, 8100, "Astral Citadel", 4500, time_to_kill_sec=6.0)

        async def transport(cmd: str) -> list[str]:
            if cmd.startswith("consider "):
                return ["The perfect match!"]
            return ["Ok."]

        gate = CommandGate(self.db, transport, clock=self.clock)
        surv = SurvivalPlanner(self.db, gate, clock=self.clock)
        combat = CombatEngine(self.db, gate, surv, clock=self.clock)
        skills = SkillsManager(self.db, gate, surv)
        equip = EquipmentManager(self.db, gate, surv)
        learning = LearningEngine(self.db, clock=self.clock)
        area_readiness = AreaReadinessManager(self.db, equipment=equip, survival=surv)
        hunting = HuntingManager(
            self.db,
            gate,
            combat=combat,
            skills=skills,
            area_readiness=area_readiness,
            learning=learning,
        )
        planner = TaskPlanner(
            self.db,
            surv,
            combat,
            skills,
            equip,
            learning=learning,
            hunting=hunting,
            area_readiness=area_readiness,
        )

        # Equip minimum gear & recall/heal spells so higher-level areas pass readiness gates
        self.db.upsert_equipped_gear(slot="wield", item_key=None, item_name="steel blade", keyword="blade", score=15.0)
        for s in ("body", "head", "arms", "legs"):
            self.db.upsert_equipped_gear(slot=s, item_key=None, item_name=f"steel {s}", keyword=s, score=10.0)
        self.db.upsert_skill("Cleric", "Spell", 5, "cure critical", 90)
        self.db.upsert_skill("Cleric", "Spell", 5, "word of recall", 90)

        # At Level 1 in Keep: picks in-room target `an orc thief` via consider, does NOT enter Lv11+ zones
        self.db.update_character_vitals(
            char_name="Ayla",
            class_name="Cleric",
            level=1,
            hp_cur=40,
            hp_max=40,
            mv_cur=100,
            mv_max=100,
            resource_type="mana",
            resource_cur=120,
            resource_max=120,
            room_vnum=1608,
            room_key=r_keep,
            room_area="Hobgoblin Keep",
            practice_points=0,
        )
        pick1 = await hunting.pick_target(
            self.db.get_character_state(),
            room_lines=["Outer Courtyard", "[Exits: north]", "an orc thief is sneaking around here."],
        )
        self.assertTrue(pick1["found"])
        self.assertEqual(self.db.get_kv("active_hunt_target"), "an orc thief")

        # Clear current room's target -> at Lv 18 graduates to Misty Woods (never Dragon Spire or Astral Citadel!)
        self.db.set_kv("active_hunt_target", None)
        self.db.update_character_vitals(level=18, hp_cur=240, hp_max=240, room_vnum=1608, room_key=r_keep, room_area="Hobgoblin Keep")
        hz_18 = hunting.find_best_hunting_zone_or_room(self.db.get_character_state())
        self.assertIsNotNone(hz_18)
        assert hz_18 is not None
        self.assertEqual(hz_18["area"], "Misty Woods")

        # At Lv 45 -> graduates to Dragon Spire
        self.db.update_character_vitals(level=45, hp_cur=600, hp_max=600, room_vnum=3100, room_key=r_woods, room_area="Misty Woods")
        hz_45 = hunting.find_best_hunting_zone_or_room(self.db.get_character_state())
        self.assertIsNotNone(hz_45)
        assert hz_45 is not None
        self.assertEqual(hz_45["area"], "Dragon Spire")

        # At Lv 85 -> TaskPlanner selects Astral Citadel via HuntingManager graduation
        self.db.update_character_vitals(level=85, hp_cur=1200, hp_max=1200, room_vnum=5100, room_key=r_spire, room_area="Dragon Spire")
        plan_85 = planner.plan_next_task(self.db.get_character_state())
        self.assertEqual(plan_85.task_type, "travel")
        self.assertIn(plan_85.metadata.get("action"), ("move_to_mob_room", "relocate_zone"))
        self.assertIn(plan_85.target, (r_astral, "Astral Citadel"))
        hz_85 = hunting.find_best_hunting_zone_or_room(self.db.get_character_state())
        self.assertIsNotNone(hz_85)
        assert hz_85 is not None
        self.assertEqual(hz_85["area"], "Astral Citadel")


class TestMultiStepQuestPersistenceAndRiddles(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "test.db"
        self.db = BotDatabase(self.db_path)
        self.clock = FakeClock()

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    async def test_multistep_quest_riddle_interrupt_resume_and_turnin(self) -> None:
        r_clerk = self.db.upsert_room(100, "Guild Hall", "Knat", visited=True)
        r_shrine = self.db.upsert_room(200, "Ancient Shrine", "Misty Woods", visited=True)
        self.db.upsert_room_exit(r_clerk, "north", to_room_key=r_shrine, to_vnum=200, verified=True)
        self.db.upsert_room_exit(r_shrine, "south", to_room_key=r_clerk, to_vnum=100, verified=True)

        self.db.upsert_quest_giver(
            room_key=r_clerk,
            mob_name="Elder Bram",
            area="Knat",
            trigger_text="Elder Bram says, 'Say seek wisdom for a task.'",
            requested_phrase="seek wisdom",
        )
        self.db.upsert_help_topic(
            primary_keyword="QUESTS",
            min_level=0,
            aliases=["QUESTS"],
            keywords_raw="QUESTS",
            body_plain="Commands: quests, quest complete, give <item> <npc>. Reward: 500 xp, 10 qp.",
        )

        # Known riddle answer in riddle_bank
        r_q = "What has keys but opens no locks?"
        self.db.upsert_riddle(
            text=r_q,
            normalized_text=normalize_riddle_text(r_q),
            answer="piano",
            source="test",
            success_count_delta=1,
            needs_review=False,
        )

        # Build a 4-step quest: travel_location -> riddle -> acquire_item -> turn_in
        steps = [
            {"step": "travel_location", "target": "Ancient Shrine", "area": "Misty Woods", "done": False},
            {"step": "check_hidden_discoveries", "target": "Misty Woods", "done": False},
            {"step": "riddle", "question": "What has keys but opens no locks?", "done": False},
            {"step": "acquire_item", "target": "sunstone", "count": 1, "progress": 0, "done": False},
            {"step": "turn_in", "npc": "Elder Bram", "item": "sunstone", "done": False},
        ]
        self.db.upsert_quest_record(
            name="Trial of the Shrine",
            raw_line="Fetch a sunstone from Misty Woods and return to Elder Bram",
            status="pending",
            objective_type="item",
            target_item="sunstone",
            target_area="Misty Woods",
            quest_type="fetch_item",
            source_type="clerk",
            giver_room_key=r_clerk,
            requirements={
                "quest_type": "fetch_item",
                "target_item": "sunstone",
                "target_area": "Misty Woods",
                "target_room": "Ancient Shrine",
                "return_npc": "Elder Bram",
                "requires_turn_in": True,
                "riddle_question": "What has keys but opens no locks?",
            },
            steps=steps,
            current_step_index=0,
        )
        self.db.update_character_vitals(
            char_name="Ayla",
            class_name="Cleric",
            level=20,
            hp_cur=200,
            hp_max=200,
            mv_cur=100,
            room_vnum=100,
            room_key=r_clerk,
            room_area="Knat",
        )

        sent_cmds: list[str] = []
        active_db_box: list[BotDatabase] = [self.db]

        async def transport(cmd: str) -> list[str]:
            sent_cmds.append(cmd)
            if cmd == "north":
                active_db_box[0].update_character_vitals(room_vnum=200)
                return [
                    "Ancient Shrine",
                    "[Exits: south]",
                    "[BOT|200/200hp 100/100mana 0/0bp 100/100mv 0 0/1000 day Room:<#200>]",
                ]
            if cmd == "south":
                active_db_box[0].update_character_vitals(room_vnum=100)
                return [
                    "Guild Hall",
                    "[Exits: north]",
                    "[BOT|200/200hp 100/100mana 0/0bp 100/100mv 0 0/1000 day Room:<#100>]",
                ]
            if cmd == "say piano":
                return ["The shrine pedestal clicks open, revealing a sunstone!"]
            if cmd == "get sunstone":
                return ["You get a glowing sunstone."]
            if cmd == "give sunstone bram":
                return [
                    "You give a glowing sunstone to Elder Bram.",
                    "Elder Bram says, 'Thank you!'",
                    "You have completed the quest! Reward: 500 xp and 10 quest points.",
                ]
            if cmd == "give token bram":
                return [
                    "You give a small token to Elder Bram.",
                    "Elder Bram says, 'Thank you!'",
                ]
            return ["Ok."]

        gate = CommandGate(self.db, transport, clock=self.clock)
        surv = SurvivalPlanner(self.db, gate, clock=self.clock)
        qm = QuestManager(self.db, gate, surv, riddle_pacing_sec=0.0)
        mapper = WorldMapper(self.db, gate, mirror_to_mudlet=False, clock=self.clock)

        # Step 1: travel -> hidden -> solve riddle; pauses before acquire_item so #botstop reload can be tested
        res1 = await qm.run_quest_step(target_quest="Trial of the Shrine", mapper=mapper)
        self.assertTrue(res1["executed"])
        self.assertFalse(res1["completed"])
        self.assertEqual(res1["step"], "riddle")
        self.assertIn("north", sent_cmds)
        self.assertIn("say piano", sent_cmds)

        q_mid = self.db.get_quest("Trial of the Shrine")
        assert q_mid is not None
        self.assertEqual(q_mid["current_step_index"], 3)

        # Simulate #botstop + full DB reload from disk before resuming
        self.db.close()
        reloaded_db = BotDatabase(self.db_path)
        active_db_box[0] = reloaded_db
        try:
            gate2 = CommandGate(reloaded_db, transport, clock=self.clock)
            surv2 = SurvivalPlanner(reloaded_db, gate2, clock=self.clock)
            qm2 = QuestManager(reloaded_db, gate2, surv2, riddle_pacing_sec=0.0)
            mapper2 = WorldMapper(reloaded_db, gate2, mirror_to_mudlet=False, clock=self.clock)

            # Step 2 (after reload): does NOT re-run riddle; acquires sunstone -> advances to turn_in
            res2 = await qm2.run_quest_step(target_quest="Trial of the Shrine", mapper=mapper2)
            self.assertTrue(res2["executed"])
            self.assertFalse(res2["completed"])
            self.assertEqual(res2["next_step"], "turn_in")
            self.assertEqual(sent_cmds.count("say piano"), 1)
            self.assertIn("get sunstone", sent_cmds)

            # Step 3: navigates back to Elder Bram and turns in
            res3 = await qm2.run_quest_step(target_quest="Trial of the Shrine", mapper=mapper2)
            self.assertTrue(res3["executed"])
            self.assertTrue(res3["completed"])
            self.assertEqual(res3["step"], "turn_in")
            self.assertIn("south", sent_cmds)
            self.assertIn("give sunstone bram", sent_cmds)
            q_done = reloaded_db.get_quest("Trial of the Shrine")
            assert q_done is not None
            self.assertEqual(q_done["status"], "completed")

            # A generic give/thank-you acknowledgement must not certify a quest turn-in.
            reloaded_db.upsert_quest_record(
                name="Unconfirmed Shrine Turn-in",
                raw_line="Return a small token to Elder Bram",
                status="pending",
                objective_type="item",
                target_item="token",
                target_npc="Elder Bram",
                target_area="Misty Woods",
                quest_type="fetch_item",
                source_type="clerk",
                giver_room_key=r_clerk,
                requirements={
                    "quest_type": "fetch_item",
                    "target_item": "token",
                    "target_area": "Misty Woods",
                    "return_npc": "Elder Bram",
                    "requires_turn_in": True,
                },
                steps=[{"step": "turn_in", "npc": "Elder Bram", "item": "token", "done": False}],
                current_step_index=0,
            )
            res_unc = await qm2.run_quest_step(
                target_quest="Unconfirmed Shrine Turn-in",
                mapper=mapper2,
            )
            self.assertTrue(res_unc["executed"])
            self.assertFalse(res_unc["completed"])
            self.assertTrue(res_unc["needs_review"])
            q_unc = reloaded_db.get_quest("Unconfirmed Shrine Turn-in")
            assert q_unc is not None
            self.assertEqual(q_unc["status"], "needs_review")
            self.assertIn("give token bram", sent_cmds)

            # Unknown riddle with no known answer marks needs_review
            reloaded_db.upsert_quest_record(
                name="Unsolved Sphinx",
                raw_line="Answer my riddle: 'What flies forever without wings or wind?'",
                status="pending",
                objective_type="general",
                quest_type="other",
                requirements={"riddle_question": "What flies forever without wings or wind?"},
                steps=[{"step": "riddle", "question": "What flies forever without wings or wind?", "done": False}],
            )
            res_unk = await qm2.run_quest_step(target_quest="Unsolved Sphinx")
            self.assertFalse(res_unk["executed"])
            self.assertTrue(res_unk["needs_review"])
        finally:
            reloaded_db.close()
            # Re-open self.db for tearDown cleanliness
            self.db = BotDatabase(self.db_path)


if __name__ == "__main__":
    unittest.main()
