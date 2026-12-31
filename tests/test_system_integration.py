"""System-wide integration test suite for the Dawn of Demise autonomous bot.

Exercises all integrated subsystems (`BotBrain`, `BotIntegrationHub`, `BotOrchestrator`,
`TaskPlanner`, `ActivePlaySupervisor`, `MasteryCoordinator`, `CombatEngine`,
`SkillsManager`, `EquipmentManager`, `SuppliesManager`, `QuestManager`,
`HuntingManager`, `AreaLadderManager`, `AreaReadinessManager`, `SurvivalPlanner`,
`LearningEngine`, `RunAnalyzer`, `SelfImprover`, `LessonFixEngine`,
`KnowledgeManager`, `WorldIntelligenceEngine`, `LiveIntelligenceEngine`,
`LoginManager`, `PromptManager`, `CommandGate`, and `BotDatabase`) against
isolated temporary SQLite databases and deterministic Mudlet bridge doubles.
"""

from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path
from typing import Any

from dod_bot_pkg.brain import BotBrain
from dod_bot_pkg.command_gate import CommandGate, FailedActionError, COOLDOWN_TIERS_SECONDS
from dod_bot_pkg.config import ActiveCharacterSession, BotConfig, CharacterProfile
from dod_bot_pkg.integration import BotIntegrationHub
from dod_bot_pkg.login import LoginState


class FakeClock:
    def __init__(self, start: float = 20_000.0) -> None:
        self.t = float(start)

    def __call__(self) -> float:
        return self.t

    def advance(self, sec: float) -> float:
        self.t += float(sec)
        return self.t


class DummyWriter:
    def __init__(self) -> None:
        self.closed = False

    def is_closing(self) -> bool:
        return self.closed


def _make_session(name: str, char_class: str = "Warrior") -> ActiveCharacterSession:
    prof = CharacterProfile(
        profile_id=name.lower(),
        name=name,
        race="Human",
        class_name=char_class,
    )
    return ActiveCharacterSession(
        profile=prof,
        credentials=None,
        trusted_players=frozenset(),
    )


class TestSystemIntegration(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.clock = FakeClock()
        self.db_path = self.root / "integration_test.db"
        self.sent_payloads: list[dict[str, Any]] = []
        self.sim_responses: dict[str, list[str]] = {}
        self.commands_sent: list[str] = []

        cfg = BotConfig(
            db_path=str(self.db_path),
            profiles_path=str(self.root / "profiles.json"),
            credentials_path=str(self.root / "local_credentials.json"),
            knowledge_report_path=str(self.root / "knowledge_report.txt"),
            mastery_report_path=str(self.root / "mastery_report.txt"),
            quest_report_path=str(self.root / "quest_report.txt"),
            fixes_report_path=str(self.root / "fixes_report.txt"),
            knat_report_path=str(self.root / "knat_report.txt"),
            supervisor_report_path=str(self.root / "supervisor_report.txt"),
            non_combat_min_delay=0.0,
            non_combat_max_delay=0.0,
        )
        self.brain = BotBrain(
            cfg,
            clock=self.clock,
            wall_clock=self.clock,
            simulation_isolated=False,
        )
        self.brain.use_character_session(_make_session("Loriska", "Cleric"))
        self.brain.writer = DummyWriter()

        async def _fake_write_json(payload: dict[str, Any]) -> None:
            self.sent_payloads.append(dict(payload))
            if "cmd" in payload:
                cmd = str(payload.get("cmd") or "").strip()
                self.commands_sent.append(cmd)
                lines = self._dispatch_sim_command(cmd)
                for ln in lines:
                    is_p = ln.endswith(">") or "[wounded]" in ln
                    self.brain.on_incoming_line(ln, ln, is_prompt_hint=is_p)

        self.brain._write_json = _fake_write_json  # type: ignore[method-assign]
        gate = CommandGate(
            self.brain.db,
            self.brain._transport_send_and_capture,
            is_stopped=lambda: self.brain.kill_switch_active,
            clock=self.clock,
            wall_clock=self.clock,
        )
        self.brain.bind_command_gate(gate)
        self.brain.login.state = LoginState.LOGGED_IN
        self.brain.kill_switch_active = False
        self.brain.orchestrator.kill_switch_active = False
        self.brain.orchestrator.running = True
        self.brain.db.set_kv("bootstrap_done", True)
        self.brain.db.update_character_vitals(
            char_name="Loriska",
            class_name="Cleric",
            level=3,
            hp_cur=40,
            hp_max=40,
            resource_type="m",
            resource_cur=100,
            resource_max=100,
            mv_cur=100,
            mv_max=100,
            xp_cur=500,
            xp_needed=1000,
            alignment=300,
            alignment_label="Good",
            room_vnum=100,
            room_key="100::Temple Courtyard::Temple of Knat",
            room_area="Temple of Knat",
            prompt_verified=1,
        )
        self.brain.integration._last_level = 3
        self.brain.integration._last_room_key = "100::Temple Courtyard::Temple of Knat"
        self.brain.integration._last_area = "Temple of Knat"

    def tearDown(self) -> None:
        try:
            self.brain.db.close()
        finally:
            self._tmp.cleanup()

    def _dispatch_sim_command(self, cmd: str) -> list[str]:
        low = cmd.strip().lower()
        if low in self.sim_responses:
            return list(self.sim_responses[low])
        if low in ("look", "l"):
            return [
                "Temple Courtyard",
                "Quiet flagstones beneath a bright arch.",
                "Exits: north.",
                "A small cellar rat is standing here.",
                "[40/40hp 100/100m 100/100mv Room: <#100> ] >",
            ]
        if low == "consider rat":
            return [
                "A small cellar rat is no match for you, and looks weak.",
                "[40/40hp 100/100m 100/100mv Room: <#100> ] >",
            ]
        if low in ("kill rat", "k rat"):
            return [
                "Your smack grazes A small cellar rat.",
                "A small cellar rat misses you.",
                "A small cellar rat is DEAD!!",
                "You receive 45 experience points.",
                "[38/40hp 100/100m 100/100mv Room: <#100> ] >",
            ]
        return ["[40/40hp 100/100m 100/100mv Room: <#100> ] >"]

    def _seed_room_pair(self) -> None:
        self.brain.db.upsert_room(
            vnum=100,
            title="Temple Courtyard",
            area="Temple of Knat",
            description="Flagstone courtyard.",
            exits_raw="north",
            mobs_seen=["A small cellar rat"],
        )
        self.brain.db.upsert_room(
            vnum=101,
            title="Northern Cloister",
            area="Temple of Knat",
            description="Cool cloister.",
            exits_raw="south",
            mobs_seen=["A cave bat"],
        )
        self.brain.db.upsert_room_exit(
            "100::Temple Courtyard::Temple of Knat",
            "north",
            to_room_key="101::Northern Cloister::Temple of Knat",
            to_vnum=101,
        )
        self.brain.db.upsert_room_exit(
            "101::Northern Cloister::Temple of Knat",
            "south",
            to_room_key="100::Temple Courtyard::Temple of Knat",
            to_vnum=100,
        )
        self.brain.db.upsert_mob("A small cellar rat", mob_level=1, consider_text="A small cellar rat is no match for you, and looks weak.")
        self.brain.db.record_mob_spawn(
            "A small cellar rat",
            "100::Temple Courtyard::Temple of Knat",
            100,
            "Temple of Knat",
        )
        self.brain.db.upsert_area("Temple of Knat", rec_min_level=1, rec_max_level=8)
        self.brain.db.upsert_area_ladder("Temple of Knat", min_level=1, max_level=8, hub="Knat", est_xp_per_hour=50000.0)

    def test_01_central_orchestrator_flow_and_hub_attachment(self) -> None:
        self.assertIsInstance(self.brain.integration, BotIntegrationHub)
        for attr in (
            "gate",
            "orchestrator",
            "planner",
            "supervisor",
            "mastery",
            "survival",
            "combat",
            "skills",
            "equipment",
            "supplies",
            "bosses",
            "blood",
            "quests",
            "hunting",
            "area_readiness",
            "ladder",
            "knat_survey",
            "bootstrap",
            "mapper",
            "crawler",
            "catalogue",
            "learning",
            "run_analyzer",
            "self_improver",
            "lesson_engine",
            "knowledge",
            "world_intel",
            "live_intel",
            "login",
            "prompt_manager",
        ):
            sub = getattr(self.brain, attr)
            self.assertIs(getattr(sub, "integration", None), self.brain.integration, f"{attr} missing hub link")
            if hasattr(sub, "gate") and sub.gate is not None:
                self.assertIs(sub.gate, self.brain.gate, f"{attr} gate mismatch after bind_command_gate")

        self._seed_room_pair()
        seen_events: list[str] = []
        self.brain.integration.subscribe("*", lambda evt: seen_events.append(evt.event_type), name="test_spy")

        res = asyncio.run(self.brain.orchestrator.step_once())
        self.assertTrue(res.get("executed"))
        self.assertEqual(res.get("task"), "hunting")
        self.assertIn("consider rat", self.commands_sent)
        self.assertIn("kill rat", self.commands_sent)
        self.assertIn("prompt_parsed", seen_events)
        self.assertIn("fight_finished", seen_events)
        self.assertIn("task_completed", seen_events)
        # Non-zero kill XP was saved cleanly (never zeroed by premature single-line flush)
        kills = self.brain.db.conn.execute("SELECT xp_gained FROM kill_history").fetchall()
        self.assertEqual(len(kills), 1)
        self.assertEqual(int(kills[0]["xp_gained"]), 45)
        # One completed encounter must produce exactly one repeat-kill ring increment.
        self.assertEqual(self.brain.hunting.get_repeat_kill_count("A small cellar rat"), 1)
        # The same victory must update room spawn history exactly once as well.
        spawn_rows = self.brain.db.conn.execute(
            """
            SELECT kill_count FROM mob_spawns
            WHERE room_key = ? AND LOWER(mob_name) = LOWER(?)
            """,
            (self.room_key, "A small cellar rat"),
        ).fetchall()
        self.assertEqual(len(spawn_rows), 1)
        self.assertEqual(int(spawn_rows[0]["kill_count"]), 1)

    def test_02_shared_character_state_and_prompt_room_propagation(self) -> None:
        self._seed_room_pair()
        self.brain.hunting._last_where_snapshot = ("temple of knat", "100::Temple Courtyard::Temple of Knat", 0, self.clock(), [])
        self.brain.supervisor.mode = "BLOCKED"
        self.brain.supervisor._blocked_area = "Temple of Knat"
        self.brain.supervisor.blocked_reason = "test_block"

        self.brain.db.upsert_quest_record(
            name="Visit Darkwood Shrine",
            raw_line="Visit Shrine within Darkwood",
            status="in_progress",
            objective_type="explore",
            quest_type="visit_location",
            target_area="Darkwood",
            requirements={"quest_type": "visit_location", "target_room": "Shrine", "target_count": 1, "progress_count": 0},
        )
        events: list[str] = []
        self.brain.integration.subscribe("room_changed", lambda e: events.append("room_changed"))
        self.brain.integration.subscribe("quest_updated", lambda e: events.append(f"quest:{e.payload.get('quest_name')}"))

        # Simulate genuine room transition via DB + prompt_parsed (different area -> clears BLOCKED & where cache & advances quest)
        self.brain.db.update_character_vitals(
            room_vnum=250,
            room_key="250::Darkwood Shrine::Darkwood",
            room_area="Darkwood",
        )
        p_line = "[40/40hp 100/100m 99/100mv Room: <#250> ] >"
        self.brain.on_incoming_line(p_line, p_line, is_prompt_hint=True)

        self.assertIn("room_changed", events)
        self.assertIn("quest:Visit Darkwood Shrine", events)
        self.assertIsNone(self.brain.hunting._last_where_snapshot)
        self.assertEqual(self.brain.supervisor.mode, "ACTIVE")
        self.assertEqual(self.brain.supervisor.blocked_reason, "")

    def test_03_level_up_propagation_skills_hunting_ladder_equipment(self) -> None:
        self._seed_room_pair()
        self.brain.db.upsert_area("Temple of Knat", rec_min_level=1, rec_max_level=3)
        self.brain.db.upsert_area_ladder("Temple of Knat", min_level=1, max_level=3, hub="Knat", est_xp_per_hour=50000.0)
        self.brain.db.upsert_area("High Ridge", rec_min_level=4, rec_max_level=12)
        self.brain.db.upsert_area_ladder("High Ridge", min_level=4, max_level=12, hub="Knat", est_xp_per_hour=120000.0)
        self.brain.db.upsert_character_skill(
            char_name="Loriska",
            class_name="Cleric",
            skill_type="spell",
            skill_name="heal",
            unlocked_level=4,
            current_pct=0,
            adept_pct=95,
            category="survival",
            deferred_until_utc=self.clock() + 3600.0,
        )
        self.brain.skills._skill_training_backoff_until = self.clock() + 600.0
        self.brain.skills._train_stats_backoff_until = self.clock() + 600.0
        self.brain.db.set_kv("flee_avoid_mobs", {"a cave bat": {"char_level": 3, "mob_name": "A cave bat"}})
        self.brain.gate._cooldowns["planner:unreachable_zone:high ridge"] = (1, self.clock() + 300.0)

        lvl_events: list[int] = []
        skill_events: list[int] = []
        self.brain.integration.subscribe("level_up", lambda e: lvl_events.append(int(e.payload.get("new_level") or 0)))
        self.brain.integration.subscribe("skill_unlocked", lambda e: skill_events.append(int(e.payload.get("unlocked_count") or 0)))

        # Emit genuine server level-up lines through parser
        self.brain.on_incoming_line("You raise a level!! You are now level 4!", "You raise a level!! You are now level 4!")
        self.brain.on_incoming_line("You gain 8 hitpoints, 12 mana, 5 moves, and 4 practices.", "You gain 8 hitpoints, 12 mana, 5 moves, and 4 practices.")

        self.assertIn(4, lvl_events)
        self.assertTrue(skill_events and skill_events[0] >= 1)
        self.assertEqual(self.brain.skills._skill_training_backoff_until, 0.0)
        self.assertEqual(self.brain.skills._train_stats_backoff_until, 0.0)
        self.assertIsNone(
            self.brain.db.conn.execute(
                "SELECT deferred_until_utc FROM character_skills WHERE LOWER(skill_name) = 'heal'"
            ).fetchone()["deferred_until_utc"]
        )
        self.assertEqual(self.brain.db.get_kv("flee_avoid_mobs"), {})
        self.assertTrue(bool(self.brain.db.get_kv("loadout_reeval_needed")))
        self.assertFalse(self.brain.gate.is_on_cooldown("planner:unreachable_zone:high ridge"))
        self.assertEqual(str(self.brain.db.get_kv("recommended_hunting_area")), "High Ridge")

        # Planner now immediately switches priority to training newly unlocked Lv4 `heal`
        plan = self.brain.planner.plan_next_task(self.brain.db.get_character_state())
        self.assertEqual(plan.task_type, "training")
        self.assertEqual(plan.target, "heal")

    def test_04_combat_victory_flee_death_propagation(self) -> None:
        self._seed_room_pair()
        self.brain.db.upsert_quest_record(
            name="Cull Cellar Rats",
            raw_line="Slay 2 small cellar rat within Temple of Knat",
            status="in_progress",
            objective_type="kill",
            quest_type="kill_n_mobs",
            target_mob="A small cellar rat",
            target_area="Temple of Knat",
            requirements={"quest_type": "kill_n_mobs", "target_count": 2, "progress_count": 0},
        )
        self.brain.db.set_class_kv("active_hunt_target", "A cave bat")
        self.brain.db.set_kv("active_buffs", ["sanctuary"])

        # 1) Victory updates hunting ring, spawn state, quest count, and mastery snapshot
        self.brain.integration.emit(
            "fight_finished",
            {"mob_name": "A small cellar rat", "result": "victory", "xp_gained": 45},
            source="test",
        )
        self.assertEqual(self.brain.hunting.get_repeat_kill_count("A small cellar rat"), 1)
        q = self.brain.db.get_quest("Cull Cellar Rats")
        self.assertIsNotNone(q)
        self.assertIn('"progress_count": 1', str(q.get("requirements_json")))

        # 2) Flee clears active_hunt_target if fighting it, WITHOUT incrementing area deaths count
        self.brain.integration.emit(
            "fight_finished",
            {"mob_name": "A cave bat", "result": "fled", "xp_gained": 0},
            source="test",
        )
        self.assertIsNone(self.brain.db.get_class_kv("active_hunt_target"))
        area_row = self.brain.db.conn.execute(
            "SELECT deaths_recent_count FROM areas WHERE LOWER(name) = 'temple of knat'"
        ).fetchone()
        self.assertEqual(int(area_row["deaths_recent_count"] or 0), 0)

        # 3) Death line clears active buffs/debuffs, resets recovery, emits death, engages botstop
        self.brain.db.set_kv("active_buffs", ["bless"])
        self.brain.db.set_kv("active_debuffs", ["poison"])
        self.brain.on_incoming_line("You have been KILLED!!", "You have been KILLED!!")
        self.assertTrue(self.brain.kill_switch_active)
        self.assertEqual(self.brain.db.get_kv("active_buffs"), [])
        self.assertEqual(self.brain.db.get_kv("active_debuffs"), [])
        self.assertGreaterEqual(self.brain.integration.get_summary()["event_counts"].get("death", 0), 1)
        self.assertGreaterEqual(self.brain.integration.get_summary()["event_counts"].get("botstop", 0), 1)

    def test_05_equipment_and_supplies_integration(self) -> None:
        # Seed known item catalogue >= 10 item_stats rows so has_sufficient_item_data() holds
        for i in range(1, 5):
            self.brain.db.upsert_item(
                name=f"test relic {i}",
                keywords=f"relic{i}",
                wear_location="wield",
                item_type="weapon",
                level=1,
                stats=[("damroll", str(i)), ("weapon_type", "pierce"), ("damage", f"{6 + i}d1")],
                source="corpse",
            )
        self.brain.db.upsert_character_skill(
            char_name="Loriska",
            class_name="Cleric",
            skill_type="skill",
            skill_name="backstab",
            unlocked_level=1,
            current_pct=95,
            adept_pct=95,
            category="combat",
        )
        self.brain.db.upsert_character_skill(
            char_name="Loriska",
            class_name="Cleric",
            skill_type="skill",
            skill_name="kick",
            unlocked_level=1,
            current_pct=95,
            adept_pct=95,
            category="combat",
        )

        self.brain.db.upsert_help_topic(
            primary_keyword="BACKSTAB",
            min_level=1,
            aliases=["BACKSTAB"],
            keywords_raw="BACKSTAB",
            body_raw_ansi="Backstab strikes unseen from behind with a piercing weapon.",
            body_plain="Backstab strikes unseen from behind with a piercing weapon.",
        )
        self.brain.db.set_kv("loadout_reeval_needed", False)
        self.brain.db.set_kv("equipped_weapon_type", "pierce")
        self.brain.integration.emit("equipment_changed", {"slot": "wield"}, source="test")
        self.assertTrue(bool(self.brain.db.get_kv("loadout_reeval_needed")))
        rot_pierce = self.brain.skills.build_combat_rotation(class_name="Cleric", equipped_weapon_type="pierce")
        self.assertTrue(any("backstab" in a.command_template for a in rot_pierce.combat_actions))

        # Near carry limit triggers Equipment carry management in TaskPlanner
        self.brain.db.update_character_vitals(inventory_count=19, carrying_max=20, practice_points=0)
        plan = self.brain.planner.plan_next_task(self.brain.db.get_character_state())
        self.assertEqual(plan.task_type, "equipment")
        self.assertEqual((plan.metadata or {}).get("action"), "manage_carry")

    def test_06_knowledge_discovery_and_lesson_propagation(self) -> None:
        self._seed_room_pair()
        self.brain.db.set_class_kv("active_hunt_target", "A ghost rat")
        # 1) Server failure line triggers LessonFixEngine + lesson_recorded -> clears phantom target
        self.brain.on_incoming_line("They aren't here.", "They aren't here.")
        self.assertIsNone(self.brain.db.get_class_kv("active_hunt_target"))
        self.assertGreaterEqual(self.brain.integration.get_summary()["event_counts"].get("lesson_recorded", 0), 1)
        self.assertGreaterEqual(self.brain.integration.get_summary()["event_counts"].get("action_failed", 0), 1)

        # 2) Help topic arrival + discovery_updated propagates to survival regen rooms & self_improver
        self.brain.db.upsert_help_topic(
            primary_keyword="SPRING",
            min_level=0,
            aliases=["SPRING"],
            keywords_raw="SPRING",
            body_raw_ansi="The Mossy Chapel heals and restores hp faster when resting.",
            body_plain="The Mossy Chapel heals and restores hp faster when resting.",
        )
        rechecked: list[bool] = []
        orig_recheck = self.brain.self_improver.recheck_blocked_goals
        self.brain.self_improver.recheck_blocked_goals = lambda: (rechecked.append(True), orig_recheck())[1]  # type: ignore[method-assign]
        self.brain.integration.emit("discovery_updated", {"topic": "SPRING"}, source="test")
        self.assertTrue(rechecked)

    def test_07_failure_timeout_and_disconnect_recovery_no_loops(self) -> None:
        self._seed_room_pair()
        self.brain.combat._ensure_fight("A small cellar rat", "rat")
        self.assertIsNotNone(self.brain.combat.active_fight)

        # Escalating repeated failures through action_failed back off via Gate + Supervisor + Lessons (no infinite loop)
        for idx in range(3):
            self.brain.integration.emit(
                "action_failed",
                {"task_key": "travel:north", "task_type": "travel", "reason": "Alas, you cannot go that way.", "failure_text": "Alas, you cannot go that way."},
                source="test",
            )
        self.assertTrue(self.brain.gate.is_on_cooldown("integration:fail:travel:north"))
        ctx = self.brain.supervisor.lessons.build_context_key(
            task_type="travel",
            player_state=self.brain.db.get_character_state(),
            room_or_step="100::Temple Courtyard::Temple of Knat",
        )
        avoid, _ = self.brain.supervisor.lessons.should_avoid(ctx, "travel:north")
        self.assertTrue(avoid)

        # Disconnect finalizes interrupted fight and stops orchestrator safely; reconnect restores readiness
        asyncio.run(self.brain._handle_bridge_message({"type": "mud_event", "event": "unexpected_disconnect"}))
        self.assertIsNone(self.brain.combat.active_fight)
        self.assertFalse(self.brain.orchestrator.running)
        self.assertGreaterEqual(self.brain.integration.get_summary()["event_counts"].get("disconnected", 0), 1)

    def test_08_exclusive_command_gate_mudlet_authority_and_botstop(self) -> None:
        # All commands go exclusively through CommandGate -> bridge JSON {"cmd": ...}
        res = asyncio.run(self.brain.gate.send("look", cooldown_key="test:look", respect_cooldown=False))
        self.assertEqual(res.outcome, "ok")
        self.assertTrue(any(p.get("cmd") == "look" for p in self.sent_payloads))

        # Engaging #botstop immediately halts orchestrator & blocks further gate transmissions
        before_tx = self.brain.gate.transmit_count
        self.brain.combat._ensure_fight("A small cellar rat", "rat")
        self.brain.engage_botstop("#botstop")
        self.assertTrue(self.brain.kill_switch_active)
        self.assertTrue(self.brain.orchestrator.kill_switch_active)
        self.assertFalse(self.brain.orchestrator.running)
        self.assertIsNone(self.brain.combat.active_fight)
        with self.assertRaises(FailedActionError):
            asyncio.run(self.brain.gate.send("kill rat", cooldown_key="test:after_stop", respect_cooldown=False))
        self.assertEqual(self.brain.gate.transmit_count, before_tx)

    def test_09_multi_profile_isolation_loriska_and_vaelorik(self) -> None:
        # Populate Loriska-specific state + transient caches
        self.brain.db.set_kv("flee_avoid_mobs", {"a scary troll": {"char_level": 3}})
        self.brain.db.set_class_kv("active_hunt_target", "A cellar rat")
        self.brain.db.set_kv("practice_sync_meta:cleric", {"level": 3, "synced": True})
        self.brain.combat._ensure_fight("A small cellar rat", "rat")
        self.brain.gate._cooldowns["test:loriska_cd"] = (2, self.clock() + 120.0)
        self.brain.supervisor.blacklist_task("hunt:old_target", duration_sec=120.0)
        epoch_before = self.brain.integration._session_epoch

        # Switch to Vaelorik (isolated character session)
        vael_sess = _make_session("Vaelorik", "Vampire")
        self.brain.use_character_session(vael_sess)
        self.assertGreater(self.brain.integration._session_epoch, epoch_before)
        st_vael = self.brain.db.get_character_state()
        self.assertEqual(st_vael.get("char_name"), "Vaelorik")
        # Zero leakage of Loriska KV or transient caches into Vaelorik
        self.assertIsNone(self.brain.db.get_kv("flee_avoid_mobs"))
        self.assertIsNone(self.brain.db.get_class_kv("active_hunt_target"))
        self.assertIsNone(self.brain.db.get_kv("practice_sync_meta:cleric"))
        self.assertIsNone(self.brain.combat.active_fight)
        self.assertEqual(self.brain.gate._cooldowns, {})
        self.assertFalse(self.brain.supervisor.is_task_blacklisted("hunt:old_target"))

        # Give Vaelorik distinct state, then switch back to Loriska and verify Loriska restored intact
        self.brain.db.update_character_vitals(char_name="Vaelorik", class_name="Vampire", level=7)
        self.brain.db.set_class_kv("active_hunt_target", "A vampire bat")

        self.brain.use_character_session(_make_session("Loriska", "Cleric"))
        st_lor = self.brain.db.get_character_state()
        self.assertEqual(st_lor.get("char_name"), "Loriska")
        self.assertEqual(int(st_lor.get("level") or 0), 3)
        self.assertEqual(self.brain.db.get_class_kv("active_hunt_target"), "A cellar rat")
        self.assertEqual(self.brain.db.get_kv("flee_avoid_mobs"), {"a scary troll": {"char_level": 3}})
        self.assertEqual(self.brain.db.get_kv("practice_sync_meta:cleric"), {"level": 3, "synced": True})

    def test_10_provenance_separation_and_hypothesis_discipline(self) -> None:
        self._seed_room_pair()
        st = self.brain.db.get_character_state()

        # Untested help claim & player_supplied discovery fact MUST NOT drive blind avoidance or bypass verification
        self.brain.db.upsert_help_claim(
            claim_id="hc_untested_bat",
            topic="BATS",
            entity_type="mob",
            entity_name="A cave bat",
            category="combat",
            predicate="immunity",
            claim_text="Bats are immune to magic",
            source_snippet="help bats",
            provenance="documented_help",
            verification_status="untested",
            confidence=0.4,
        )
        self.brain.db.upsert_discovery_fact(
            fact_id="df_player_rat",
            entity_type="mob",
            entity_name="A small cellar rat",
            field_name="dangerous",
            fact_value=True,
            summary="Player rumor says cellar rats are dangerous",
            status="validated",
            provenance="player_supplied",
            confidence=0.9,
        )
        excl_rat, _ = self.brain.hunting.is_excluded_mob("A small cellar rat", st, room_key=st.get("room_key"))
        self.assertFalse(excl_rat)
        g_bat = self.brain.combat.get_documented_combat_guidance("A cave bat", ["cast 'magic missile'", "kill bat"])
        self.assertEqual(g_bat["verified_discovery_facts"], [])
        self.assertTrue(len(g_bat["untested_claims"]) >= 1)

        # Empirically validated live observation fact DOES participate directly in Hunting & Combat guidance
        self.brain.db.upsert_discovery_fact(
            fact_id="df_live_wisp",
            entity_type="mob",
            entity_name="A toxic wisp",
            field_name="dangerous",
            fact_value=True,
            summary="Empirically validated lethal toxic wisp",
            status="validated",
            provenance="live_observation",
            confidence=0.95,
            sample_count=5,
            clean_sample_count=5,
        )
        self.brain.db.upsert_discovery_fact(
            fact_id="df_live_wisp_imm",
            entity_type="mob",
            entity_name="A toxic wisp",
            field_name="immunity",
            fact_value="fire",
            summary="Empirically observed immune to fire",
            status="validated",
            provenance="live_observation",
            confidence=0.95,
            sample_count=4,
            clean_sample_count=4,
        )
        excl_wisp, excl_reason = self.brain.hunting.is_excluded_mob("A toxic wisp", st, room_key=st.get("room_key"))
        self.assertTrue(excl_wisp)
        self.assertIn("discovery_verified_danger", excl_reason)
        g_wisp = self.brain.combat.get_documented_combat_guidance("A toxic wisp", ["cast 'fireball'", "kill wisp"])
        self.assertIn("cast 'fireball'", g_wisp["avoid"])
        self.assertIn("kill wisp", g_wisp["neutral"])
        self.assertNotIn("cast 'fireball'", g_wisp["neutral"])


if __name__ == "__main__":
    unittest.main()
