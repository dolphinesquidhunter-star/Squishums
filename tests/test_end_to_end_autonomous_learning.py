"""End-to-end integration tests for simplified autonomous operation, Cartobot safeguards,
incremental help extraction, empirical contradiction overrides, and gated replicated experiments.
"""

from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path
from typing import Any

from dod_bot_pkg.brain import BotBrain
from dod_bot_pkg.combat import ActiveFightState, CombatActionSpec
from dod_bot_pkg.command_gate import CommandGate
from dod_bot_pkg.config import BotConfig
from dod_bot_pkg.login import LoginState


class FakeClock:
    def __init__(self, start: float = 1_700_050_000.0) -> None:
        self.t = start

    def __call__(self) -> float:
        return self.t

    def advance(self, sec: float) -> None:
        self.t += sec


class TestEndToEndAutonomousLearning(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.clock = FakeClock()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _make_brain(
        self,
        db_name: str,
        transport_fn: Any,
        *,
        clock: FakeClock | None = None,
    ) -> BotBrain:
        clk = clock or self.clock
        db_path = Path(self.tmp.name) / f"{db_name}.db"
        prof_path = Path(self.tmp.name) / f"{db_name}_profiles.json"
        cfg = BotConfig(
            db_path=str(db_path),
            profiles_path=str(prof_path),
            non_combat_min_delay=0.0,
            non_combat_max_delay=0.0,
        )
        brain = BotBrain(cfg, clock=clk, wall_clock=clk)
        brain.gate = CommandGate(
            brain.db,
            transport_fn,
            clock=clk,
            wall_clock=clk,
            is_stopped=lambda: brain.kill_switch_active,
        )
        for mod in (
            brain.mapper,
            brain.combat,
            brain.survival,
            brain.equipment,
            brain.skills,
            brain.quests,
            brain.supplies,
            brain.bosses,
            brain.hunting,
            brain.prompt_manager,
            brain.crawler,
            brain.orchestrator,
        ):
            if hasattr(mod, "gate"):
                mod.gate = brain.gate
        brain.login.state = LoginState.LOGGED_IN
        brain.kill_switch_active = False
        return brain

    def test_autonomous_cycle_blind_guard_and_bystander_safety(self) -> None:
        world_state: dict[str, Any] = {
            "vnum": 100,
            "hp": 34,
            "hp_max": 34,
            "mana": 110,
            "mana_max": 110,
            "blind": False,
            "rat_alive": True,
            "sent": [],
        }

        def prompt_line() -> str:
            return (
                f"[{world_state['hp']}/{world_state['hp_max']}hp "
                f"{world_state['mana']}/{world_state['mana_max']}m "
                f"100/100mv Room: <#{world_state['vnum']}> ] >"
            )

        async def mudlet_tx(cmd: str) -> list[str]:
            world_state["sent"].append(cmd)
            low = cmd.strip().lower()
            if low in ("look", "l"):
                if world_state["blind"] == "pitch_black":
                    lines = ["It is pitch black...", prompt_line()]
                elif world_state["blind"] == "blinded":
                    lines = ["You can't see a thing! You are blinded!", prompt_line()]
                elif world_state["vnum"] == 100:
                    lines = [
                        "Temple Courtyard",
                        "Clean stone flagstones lead onward.",
                        "Exits: north, east.",
                        prompt_line(),
                    ]
                else:
                    mobs = ["A small cellar rat is here."] if world_state["rat_alive"] else []
                    lines = [
                        "East Wing",
                        "Torchlit corridor.",
                        "Exits: west.",
                        *mobs,
                        prompt_line(),
                    ]
            elif low in ("north", "n") and world_state["vnum"] == 100:
                lines = ["Alas, you cannot go that way.", prompt_line()]
            elif low in ("east", "e") and world_state["vnum"] == 100:
                world_state["vnum"] = 101
                lines = [
                    "East Wing",
                    "Torchlit corridor.",
                    "Exits: west.",
                    "A small cellar rat is here.",
                    prompt_line(),
                ]
            elif low in ("west", "w") and world_state["vnum"] == 101:
                world_state["vnum"] = 100
                lines = [
                    "Temple Courtyard",
                    "Clean stone flagstones lead onward.",
                    "Exits: north, east.",
                    prompt_line(),
                ]
            elif low == "consider rat":
                lines = ["A small cellar rat is an easy match for you.", prompt_line()]
            elif low == "kill rat" and world_state["rat_alive"]:
                world_state["rat_alive"] = False
                world_state["hp"] = 28
                lines = [
                    "Your pound strikes A small cellar rat!",
                    "A small cellar rat is DEAD!!",
                    "You receive 45 experience points.",
                    "You get a copper coin from the corpse of A small cellar rat.",
                    prompt_line(),
                ]
            elif low == "rest":
                world_state["hp"] = world_state["hp_max"]
                lines = ["You sit down and rest.", prompt_line()]
            elif low == "stand":
                lines = ["You stand up.", prompt_line()]
            else:
                lines = ["Ok.", prompt_line()]
            for ln in lines:
                brain.on_incoming_line(ln, ln, ln == lines[-1])
            return lines

        brain = self._make_brain("cycle", mudlet_tx)
        try:
            brain.db.update_character_vitals(
                char_name="Loriska",
                class_name="Cleric",
                level=3,
                hp_cur=34,
                hp_max=34,
                resource_type="m",
                resource_cur=110,
                resource_max=110,
                prompt_verified=1,
            )
            brain.db.upsert_skill("Cleric", "Spell", 1, "cure light", 95)
            brain.db.upsert_equipped_gear(
                slot="wield",
                item_key="wooden_mace",
                item_name="a wooden mace",
                keyword="mace",
                score=10.0,
            )

            # Sync valid room 100 first, then verify blind look does NOT overwrite title/exits
            rk_ok = asyncio.run(brain.mapper.sync_current_room("Temple of Knat"))
            self.assertIsNotNone(rk_ok)
            room_ok = brain.db.get_room(rk_ok)
            self.assertEqual(room_ok["title"], "Temple Courtyard")
            exits_100 = {e["direction"] for e in brain.db.get_room_exits(rk_ok)}
            self.assertIn("north", exits_100)
            self.assertIn("east", exits_100)

            world_state["blind"] = "pitch_black"
            self.clock.advance(5.0)
            blind_rk = asyncio.run(brain.mapper.sync_current_room("Temple of Knat"))
            self.assertEqual(blind_rk, rk_ok)
            preserved = brain.db.get_room(rk_ok)
            self.assertEqual(preserved["title"], "Temple Courtyard")

            world_state["blind"] = "blinded"
            self.clock.advance(5.0)
            asyncio.run(brain.mapper.sync_current_room("Temple of Knat"))
            self.assertEqual(brain.db.get_room(rk_ok)["title"], "Temple Courtyard")
            self.clock.advance(35.0)
            world_state["blind"] = False

            # Aggressive high-level bystander blocks hunting in room when present alongside rat
            rk_bystander = brain.db.upsert_room(199, "Danger Hall", "Temple of Knat", visited=True)
            brain.db.upsert_mob("An aggressive ogre", mob_level=25, aggro=True)
            brain.db.record_mob_spawn("An aggressive ogre", rk_bystander, 199, "Temple of Knat")
            brain.db.conn.execute(
                "UPDATE rooms SET mobs_seen_json = ? WHERE room_key = ?",
                ('["An aggressive ogre is here.", "A small cellar rat is here."]', rk_bystander),
            )
            brain.db.conn.commit()
            bystander_pick = asyncio.run(
                brain.hunting.pick_target(
                    {**brain.db.get_character_state(), "room_key": rk_bystander},
                    room_lines=[
                        "Danger Hall",
                        "Exits: south.",
                        "An aggressive ogre is here.",
                        "A small cellar rat is here.",
                    ],
                )
            )
            self.assertFalse(bystander_pick["found"])
            self.assertIn("aggressive_high_level_bystander", str(bystander_pick.get("reason") or ""))

            # Run autonomous exploration from room 100 -> room 101 combat + rest cycle via orchestrator
            brain.db.set_kv("starter_bootstrap_done", True)
            brain.db.set_kv("kill_switch_active", False)
            brain.db.save_command_capture("help Cleric", "Cleric spells", "Cleric spells")
            brain.db.save_command_capture("areas", "Temple of Knat", "Temple of Knat")
            brain.db.upsert_command_registry(command_name="where", category="info", help_verified=True)
            brain.orchestrator.start("#botstart")
            for _ in range(25):
                if not world_state["rat_alive"] and brain.db.get_character_state().get("hp_cur") == 34:
                    break
                asyncio.run(brain.orchestrator.step_once())
                self.clock.advance(1.5)

            self.assertFalse(world_state["rat_alive"])
            enc_claims = brain.knowledge.get_effective_guidance("A small cellar rat", domain="combat_encounter")
            self.assertFalse(enc_claims["avoid_mob"])
            needs = brain.planner.assess_needs(brain.db.get_character_state())
            self.assertIn("knowledge_summary", needs)
        finally:
            brain.db.close()

    def test_cartobot_finish_off_nearly_dead_vs_safety_overrides(self) -> None:
        async def noop_tx(cmd: str) -> list[str]:
            return [cmd]

        brain = self._make_brain("flee_finish", noop_tx)
        try:
            brain.db.update_character_vitals(
                char_name="Loriska",
                class_name="Cleric",
                level=10,
                hp_cur=28,
                hp_max=100,
                resource_type="m",
                resource_cur=100,
                resource_max=100,
                in_combat=True,
                prompt_verified=1,
            )
            brain.combat.active_fight = ActiveFightState(
                mob_name="a cellar rat",
                target_keyword="rat",
                room_key="100::Cellar::Knat",
                room_vnum=100,
                area="Knat",
                start_ts=self.clock(),
                last_round_ts=self.clock(),
                max_burst=10,
            )
            brain.combat.last_hp_pct = 0.28
            brain.combat.active_fight.last_condition = "nearly dead"
            brain.combat._recent_fight_lines = ["a cellar rat is nearly dead!"]
            flee, why = brain.combat.should_flee()
            self.assertFalse(flee, f"Expected finish-off, got {why}")

            # Same nearly dead mob, but >40% single-round burst -> MUST flee
            brain.combat.active_fight.max_burst = 45
            brain.combat.active_fight.round_damages = [45]
            flee_burst, why_burst = brain.combat.should_flee()
            self.assertTrue(flee_burst)
            self.assertTrue(
                "burst" in str(why_burst).lower() or "40%" in str(why_burst).lower() or "low_hp" in str(why_burst).lower(),
                f"Unexpected burst flee reason: {why_burst}",
            )

            # Normal scratched mob at 28% HP -> MUST flee
            brain.combat.active_fight.max_burst = 8
            brain.combat.active_fight.round_damages = [8]
            brain.combat.active_fight.last_condition = "a few scratches"
            brain.combat._recent_fight_lines = ["a cellar rat has a few scratches."]
            flee_low, why_low = brain.combat.should_flee()
            self.assertTrue(flee_low)
            self.assertEqual(why_low, "low_hp:28.00%<40%")
        finally:
            brain.db.close()

    def test_incremental_help_extraction_resumes_across_restarts(self) -> None:
        async def noop_tx(cmd: str) -> list[str]:
            return []

        topics = [
            ("ARMOR", "Level: 1\nCost: 5 mana\nSyntax: cast armor\nImproves armor class."),
            ("CURE", "Level: 1\nCost: 10 mana\nSyntax: cast 'cure light'\nRestores health."),
            ("RECALL", "Level: 5\nCost: 10 mana\nSyntax: recall\nTransports you home."),
            ("SANCTUARY", "Level: 15\nCost: 75 mana\nReduces incoming damage by half."),
            ("BLESS", "Level: 3\nCost: 5 mana\nImproves hitroll and saves."),
        ]

        brain1 = self._make_brain("help_resume", noop_tx)
        try:
            for kw, body in topics:
                brain1.db.upsert_help_topic(
                    primary_keyword=kw,
                    min_level=1,
                    aliases=[kw],
                    keywords_raw=kw,
                    body_plain=body,
                )
            p1 = brain1.knowledge.extract_from_all_help_topics(max_topics=2, incremental=True)
            self.assertEqual(p1["topics_processed"], 2)
            self.assertEqual(p1["remaining_topics"], 3)
            self.assertGreaterEqual(p1["claims_created"], 2)
        finally:
            brain1.db.close()

        # Reopen fresh BotBrain on the same SQLite database and resume checkpoint
        brain2 = self._make_brain("help_resume", noop_tx)
        try:
            p2 = brain2.knowledge.extract_from_all_help_topics(max_topics=2, incremental=True)
            self.assertEqual(p2["topics_skipped_unchanged"], 2)
            self.assertEqual(p2["topics_processed"], 2)
            self.assertEqual(p2["remaining_topics"], 1)

            p3 = brain2.knowledge.extract_from_all_help_topics(max_topics=2, incremental=True)
            self.assertEqual(p3["topics_skipped_unchanged"], 4)
            self.assertEqual(p3["topics_processed"], 1)
            self.assertEqual(p3["remaining_topics"], 0)

            summary = brain2.knowledge.get_coverage_summary()
            self.assertGreaterEqual(summary["by_source_type"].get("help", 0), 5)
        finally:
            brain2.db.close()

    def test_empirical_contradiction_overrides_claims_and_live_combat_hunting(self) -> None:
        sent_cmds: list[str] = []

        async def tx(cmd: str) -> list[str]:
            sent_cmds.append(cmd)
            return ["Ok."]

        brain1 = self._make_brain("contradict", tx)
        try:
            brain1.db.update_character_vitals(
                char_name="Loriska",
                class_name="Cleric",
                level=4,
                hp_cur=40,
                hp_max=40,
                resource_type="m",
                resource_cur=100,
                resource_max=100,
                prompt_verified=1,
            )
            # Optimistic player claim that "a cellar slime" is harmless & safe
            brain1.knowledge.submit_player_claim(
                "A cellar slime is harmless and safe for beginners.",
                player_name="helper",
                subject="a cellar slime",
                domain="combat_encounter",
                predicate="encounter_danger",
                effects={"safe": True, "recommended_avoid": False},
            )
            rk = brain1.db.upsert_room(300, "Slimy Pit", "Sewers", visited=True)
            brain1.db.upsert_mob(
                "a cellar slime",
                mob_level=3,
                consider_text="a cellar slime is no match for you, and looks weak.",
            )

            # Simulate real fight where cellar slime is immune to "cause light" and kills player
            brain1.combat.active_fight = ActiveFightState(
                mob_name="a cellar slime",
                target_keyword="slime",
                room_key=rk,
                room_vnum=300,
                area="Sewers",
                start_ts=self.clock(),
                last_round_ts=self.clock(),
                player_level_snapshot=4,
                player_max_hp_snapshot=40,
                consider_text_snapshot="a cellar slime is no match for you, and looks weak.",
            )
            brain1.combat.feed_line("a cellar slime is unaffected by your cause light!")
            brain1.combat.feed_line("a cellar slime obliterates you!")
            brain1.combat.feed_line("You have been KILLED!!")
            if brain1.combat.active_fight is not None:
                brain1.combat._finalize_fight("death", notes="slime burst")
        finally:
            brain1.db.close()

        # Reopen fresh BotBrain and verify empirical reality overrides optimistic claims live
        sent_cmds.clear()
        brain2 = self._make_brain("contradict", tx)
        try:
            g_enc = brain2.knowledge.get_effective_guidance("a cellar slime", domain="combat_encounter")
            self.assertTrue(g_enc["avoid_mob"])
            self.assertTrue(g_enc["contradictions_detected"])
            self.assertTrue(g_enc["prefer_empirical_override"])
            self.assertGreaterEqual(len(g_enc["refuted_claims"]), 2)

            g_mech = brain2.knowledge.get_effective_guidance("a cellar slime", domain="combat_mechanic")
            self.assertIn("cause light", g_mech["immune_actions"])

            st = brain2.db.get_character_state()
            excl, why = brain2.hunting.is_excluded_mob("a cellar slime", st, room_key="300::Slimy Pit::Sewers")
            self.assertTrue(excl)
            self.assertIn("empirical", why)

            # TaskPlanner refuses active_hunt_target pointing at empirically deadly mob
            brain2.db.set_class_kv("active_hunt_target", "a cellar slime")
            plan = brain2.planner.plan_next_task(st)
            self.assertNotEqual(plan.metadata.get("mob_name"), "a cellar slime")

            # CombatEngine skips immune spell and uses non-immune fallback attack
            actions = [
                CombatActionSpec(
                    command_template="cast 'cause light' {target}",
                    cooldown_key="cause_light",
                    resource_cost=10,
                    skill_name="cause light",
                ),
                CombatActionSpec(
                    command_template="kill {target}",
                    cooldown_key="kill",
                ),
            ]
            brain2.db.update_character_vitals(in_combat=True, hp_cur=40, hp_max=40)
            step = asyncio.run(
                brain2.combat.run_combat_step(
                    target_keyword="slime",
                    actions=actions,
                    mob_name="a cellar slime",
                )
            )
            self.assertEqual(step["action"], "kill slime")
            self.assertNotIn("cast 'cause light' slime", sent_cmds)
        finally:
            brain2.db.close()

    def test_gated_experiment_and_replication_persist_across_restarts(self) -> None:
        async def noop_tx(cmd: str) -> list[str]:
            return []

        brain1 = self._make_brain("exp_rep", noop_tx)
        try:
            for i in range(6):
                brain1.db.record_mob_encounter(
                    mob_name="a bog rat",
                    outcome="victory",
                    utc_epoch=self.clock() - 100 + i,
                    player_level=5,
                    player_max_hp=100,
                    damage_taken=12,
                    max_burst=8,
                    avg_dpr=4.0,
                    xp_gained=50,
                    duration_sec=5.0,
                    area="Bog",
                )
            brain1.db.upsert_help_topic(
                primary_keyword="ARMOR",
                min_level=1,
                aliases=["ARMOR"],
                keywords_raw="ARMOR",
                body_plain="Level: 1\nCost: 5 mana\nImproves armor class.",
            )
            brain1.knowledge.extract_from_all_help_topics()

            # Unsafe states must block experiments
            brain1.db.update_character_vitals(
                hp_cur=50, hp_max=100, in_combat=False, room_area="Bog"
            )
            ok_low_hp, why_hp = brain1.self_improver.can_run_safe_experiment()
            self.assertFalse(ok_low_hp)
            self.assertIn("low_hp", why_hp)

            brain1.db.update_character_vitals(hp_cur=95, hp_max=100, in_combat=True)
            ok_combat, why_c = brain1.self_improver.can_run_safe_experiment()
            self.assertFalse(ok_combat)
            self.assertEqual(why_c, "in_combat")

            # Safe state allows guarded experiment
            brain1.db.update_character_vitals(hp_cur=95, hp_max=100, in_combat=False)
            ok_safe, _ = brain1.self_improver.can_run_safe_experiment()
            self.assertTrue(ok_safe)

            # Settle 1st kept experiment -> replications=1 (NOT corroborated yet)
            brain1.db.insert_strategy_experiment(
                domain="gear_weights",
                scope="Cleric",
                hypothesis="prioritize_mana_wis",
                param_key="gear_weights",
                old_value={"resource": 0.65},
                new_value={"resource": 2.5, "wisdom": 6.5},
                baseline_metric=100.0,
                baseline_samples=6,
                target_samples=2,
            )
            brain1.self_improver._record_experiment_replication(
                domain="gear_weights",
                scope="Cleric",
                hypothesis="prioritize_mana_wis",
                param_key="gear_weights",
                old_value={"resource": 0.65},
                new_value={"resource": 2.5, "wisdom": 6.5},
                kept=True,
                baseline_metric=100.0,
                trial_metric=135.0,
                trial_samples=4,
            )
            rep1 = brain1.self_improver.get_replication_status(
                "gear_weights", "Cleric", "prioritize_mana_wis"
            )
            self.assertEqual(rep1["replications"], 1)
            self.assertFalse(rep1["verified"])

            claims_1 = brain1.knowledge.query_claims(domain="gear_weights", verification_status="corroborated")
            self.assertEqual(claims_1, [])
            eq_before = brain1.equipment.get_effective_stat_weights(class_name="Cleric", level=5)
            self.assertIn("hp", eq_before)
        finally:
            brain1.db.close()

        # Reopen fresh BotBrain and replicate a 2nd successful kept trial -> now promoted to corroborated
        brain2 = self._make_brain("exp_rep", noop_tx)
        try:
            brain2.self_improver._record_experiment_replication(
                domain="gear_weights",
                scope="Cleric",
                hypothesis="prioritize_mana_wis",
                param_key="gear_weights",
                old_value={"resource": 0.65},
                new_value={"resource": 2.5, "wisdom": 6.5},
                kept=True,
                baseline_metric=120.0,
                trial_metric=150.0,
                trial_samples=4,
            )
            rep2 = brain2.self_improver.get_replication_status(
                "gear_weights", "Cleric", "prioritize_mana_wis"
            )
            self.assertEqual(rep2["replications"], 2)
            self.assertTrue(rep2["verified"])

            claims_2 = brain2.knowledge.query_claims(domain="gear_weights", verification_status="corroborated")
            self.assertEqual(len(claims_2), 1)
            self.assertTrue(claims_2[0]["effects"]["replicated"])

            # EquipmentManager picks up replicated corroborated gear_weights claim automatically
            weights = brain2.equipment.get_effective_stat_weights(class_name="Cleric", level=5)
            self.assertEqual(weights["resource"], 2.5)
            self.assertEqual(weights["wisdom"], 6.5)
        finally:
            brain2.db.close()

    def test_immediate_botstop_and_disconnect_reconnect_isolation(self) -> None:
        sent: list[str] = []

        async def tx(cmd: str) -> list[str]:
            sent.append(cmd)
            return ["Ok."]

        brain = self._make_brain("stop_iso", tx)
        try:
            brain.orchestrator.start("#botstart")
            asyncio.run(brain._handle_bridge_message({"type": "control", "action": "botstop", "reason": "#botstop"}))
            self.assertTrue(brain.kill_switch_active)
            self.assertTrue(brain.orchestrator.is_stopped())

            res = asyncio.run(brain.orchestrator.step_once())
            self.assertFalse(res.get("executed"))
            self.assertEqual(sent, [])

            # Disconnected / reconnected Mudlet session events must respect kill switch & reconnect cleanly
            asyncio.run(brain._handle_bridge_message({"type": "mud_event", "event": "unexpected_disconnect"}))
            self.assertFalse(brain.login.is_logged_in)
            asyncio.run(brain._handle_bridge_message({"type": "mud_event", "event": "reconnected"}))
            self.assertEqual(brain.login.state, LoginState.WAIT_NAME)
            asyncio.run(brain.login.process_line("[34/34hp 110/110m 100/100mv Room: <#100> ] >"))
            self.assertTrue(brain.login.is_logged_in)
            self.assertTrue(brain.kill_switch_active)
        finally:
            brain.db.close()


if __name__ == "__main__":
    unittest.main()
