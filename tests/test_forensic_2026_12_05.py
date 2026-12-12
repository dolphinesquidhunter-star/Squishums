"""Regression tests covering every defect and mechanic uncovered in the 2026-12-05 live log."""

from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path
from typing import Any, Optional

from dod_bot_pkg.bosses import BossEngine
from dod_bot_pkg.brain import BotBrain
from dod_bot_pkg.combat import CombatActionSpec, CombatEngine
from dod_bot_pkg.command_gate import CommandGate
from dod_bot_pkg.config import BotConfig
from dod_bot_pkg.db import BotDatabase
from dod_bot_pkg.equipment import EquipmentManager
from dod_bot_pkg.hunting import HuntingManager
from dod_bot_pkg.knowledge import (
    EMPIRICAL_2026_12_05_SEEDS,
    EMPIRICAL_KNOWLEDGE_SEED_VERSION,
    KnowledgeManager,
    seed_empirical_log_knowledge,
)
from dod_bot_pkg.mapper import WorldMapper, parse_look_block
from dod_bot_pkg.parser import (
    StreamParser,
    is_non_mob_entity,
    looks_like_prompt,
    split_fused_prompt_line,
)
from dod_bot_pkg.planner import TaskPlanner
from dod_bot_pkg.skills import SkillsManager
from dod_bot_pkg.supplies import SuppliesManager
from dod_bot_pkg.survival import SurvivalPlanner


class FakeClock:
    def __init__(self, start: float = 10_000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class ScriptedTransport:
    def __init__(self, script: dict[str, list[str]]) -> None:
        self.script = {k.lower(): list(v) for k, v in script.items()}
        self.default_lines: dict[str, list[str]] = {
            "help practice": [
                "PRACTICE",
                "Syntax: practice <skill|spell>",
                "Improves unlocked skills/spells up to trainer cap.",
            ],
            "help style": [
                "STYLE",
                "Syntax: style <standard|evasive|aggressive|berserk|defensive>",
                "Adopt a combat fighting style.",
            ],
        }
        self.sent: list[str] = []

    async def __call__(self, cmd: str) -> list[str]:
        self.sent.append(cmd)
        key = cmd.strip().lower()
        if key in self.script:
            return list(self.script[key])
        if key in self.default_lines:
            return list(self.default_lines[key])
        return [f"Executed {cmd}"]


class TestForensic20261205(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "forensic.db"
        self.clock = FakeClock()
        self.wall = FakeClock(1_700_500_000.0)
        self.db = BotDatabase(self.db_path, wall_clock=self.wall)

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def _make_brain(self) -> BotBrain:
        cfg = BotConfig(
            db_path=str(self.db_path),
            profiles_path=str(Path(self.tmp.name) / "missing_profiles.json"),
            non_combat_min_delay=0.0,
            non_combat_max_delay=0.0,
        )
        return BotBrain(cfg, clock=self.clock, wall_clock=self.wall)

    # 1. Prompts: word alignment, negative HP, fused trailing lines, 80-col wraps, Lua bridge
    def test_prompts_word_alignment_negative_hp_fused_and_wrapped(self) -> None:
        parser = StreamParser()

        events_neg = parser.feed_line(
            "[BOT|-10/56hp 56/140m 0/14bp 184/230mv evil 35505/12495 night Room:<#1688> Style:S Flags:] >",
            is_prompt_hint=True,
        )
        self.assertEqual(len(events_neg), 1)
        evt_neg = events_neg[0]
        self.assertEqual(evt_neg.kind, "prompt_standard")
        self.assertEqual(evt_neg.data["hp_cur"], -10)
        self.assertEqual(evt_neg.data["hp_max"], 56)
        self.assertEqual(evt_neg.data["alignment_label"], "evil")
        self.assertNotIn("alignment", evt_neg.data)
        self.assertEqual(evt_neg.data["room_vnum"], 1688)

        # Fused prompt + text splitting
        fused_1 = "[BOT|56/56hp 140/140m 0/14bp 196/230mv evil 30527/17473 dusk Room:<#1682> Style:S Flags:] >Study"
        self.assertTrue(looks_like_prompt(fused_1))
        p_part, t_part = split_fused_prompt_line(fused_1)
        self.assertTrue(p_part.endswith("] >"))
        self.assertEqual(t_part, "Study")

        fused_2 = (
            "<BOTF|29/56hp 62/140m 0/14bp 223/230mv evil 48441/3559 night Room:<#1680> "
            "Style:E Flags: Opp:nasty wounds>You nearly trip in a lame attempt to adopt an evasive fighting style."
        )
        p2, t2 = split_fused_prompt_line(fused_2)
        self.assertTrue(p2.endswith("Opp:nasty wounds>"))
        self.assertEqual(
            t2,
            "You nearly trip in a lame attempt to adopt an evasive fighting style.",
        )

        # End-to-end 80-col wrapped <BOTF|... line in BotBrain
        brain = self._make_brain()
        try:
            brain.on_incoming_line(
                "<BOTF|29/56hp 62/140m 0/14bp 223/230mv evil 48441/3559 night Room:<#1680> Style:E Flags: Opp:nasty ",
                "<BOTF|29/56hp 62/140m 0/14bp 223/230mv evil 48441/3559 night Room:<#1680> Style:E Flags: Opp:nasty ",
            )
            brain.on_incoming_line(
                "wounds>You nearly trip in a lame attempt to adopt an evasive fighting style.",
                "wounds>You nearly trip in a lame attempt to adopt an evasive fighting style.",
            )
            st = brain.db.get_character_state()
            self.assertEqual(st["hp_cur"], 29)
            self.assertEqual(st["room_vnum"], 1680)
            self.assertEqual(st["alignment_label"], "evil")
            self.assertTrue(st["in_combat"])
            self.assertEqual(len(brain._seen_unrecognised_prompts), 0)
            self.assertNotEqual(brain.panel_alert, "PROMPT FORMAT NOT RECOGNISED")
        finally:
            brain.db.close()

        # Mudlet Lua bridge preserves existing positive check AND handles negative/fused prompts
        lua_src = (
            Path(__file__).resolve().parent.parent / "mudlet" / "dod_bot_bridge.lua"
        ).read_text(encoding="utf-8")
        self.assertIn("^%[bot|%-%d+/%d+hp%s+.-%d+/%d+mv.-%]%s*>$", lua_src)
        self.assertIn("^<botf|%-%d+/%d+hp%s+.-%d+/%d+mv.-opp:.*>$", lua_src)

    # 2. NPC tells vs Real player tells + `who` online player tracking
    def test_npc_tells_do_not_halt_while_real_player_tells_do(self) -> None:
        brain = self._make_brain()
        try:
            brain.kill_switch_active = False
            # Capture `who` player list
            brain.on_incoming_line(
                "[15 Hum Cle] KidViztrex the Master of War",
                "[15 Hum Cle] KidViztrex the Master of War",
            )
            self.assertIn("kidviztrex", {p.lower() for p in brain.online_players})

            # NPC tells from Gurg, Oleidon, and Avatar of Hilorex MUST NOT engage kill switch
            for npc_tell in (
                'Gurg tells you, "I make what can, so only take what need."',
                "Oleidon, the skills master tells you. 'You'll have to practice it on your own now...'",
                'The Avatar of Hilorex tells you, "that will help you with your movements."',
            ):
                brain.on_incoming_line(npc_tell, npc_tell)
                self.assertFalse(brain.kill_switch_active, f"NPC tell falsely halted: {npc_tell}")

            # Real player tell (Kid) MUST engage kill switch
            kid_tell = 'Kid tells you, "Saw you were going to die.. be more careful."'
            brain.on_incoming_line(kid_tell, kid_tell)
            self.assertTrue(brain.kill_switch_active)
            self.assertIn("MESSAGE from Kid: bot stopped", str(brain.panel_alert or ""))
            self.assertIn("tell_from:Kid", str(brain.orchestrator.current_reason or ""))

            # Also verify Zeus still halts
            brain.kill_switch_active = False
            brain.on_incoming_line('Zeus tells you, "stop"', 'Zeus tells you, "stop"')
            self.assertTrue(brain.kill_switch_active)
            self.assertIn("MESSAGE from Zeus: bot stopped", str(brain.panel_alert or ""))
            self.assertIn("tell_from:Zeus", str(brain.orchestrator.current_reason or ""))
        finally:
            brain.db.close()

    # 3. Non-mob entity filtering & room title protection
    def test_non_mob_entities_and_interleaved_room_lines_filtered(self) -> None:
        for non_mob in (
            "newbie message board",
            "A wooden newbie message board is mounted here.",
            "delicious fig",
            "delicious fig suddenly",
            "A delicious fig suddenly appears.",
            "burnt heart",
            "Kid",
            "KidViztrex",
            "Cartobot",
        ):
            self.assertTrue(is_non_mob_entity(non_mob), f"Should filter non-mob: {non_mob}")

        # DB methods refuse to store non-mobs / real players
        self.db.upsert_mob("KidViztrex")
        self.db.upsert_mob("newbie message board")
        self.db.record_mob_spawn("delicious fig suddenly", room_key="1716::Underground Hideout::Hobgoblin Keep", room_vnum=1716, area="Hobgoblin Keep")
        self.db.upsert_mob_danger_stats(
            mob_name="Kid",
            danger_score=50.0,
            max_burst=10,
            avg_dpr=5.0,
            deaths=1,
        )
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) AS c FROM mobs").fetchone()["c"], 0)
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) AS c FROM mob_spawns").fetchone()["c"], 0)
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) AS c FROM mob_danger_stats").fetchone()["c"], 0)

        # BossEngine & HuntingManager reject non-mob targets
        gate = CommandGate(self.db, ScriptedTransport({}), clock=self.clock)
        surv = SurvivalPlanner(self.db, gate, clock=self.clock, wall_clock=self.wall)
        bosses = BossEngine(self.db, gate, surv, clock=self.clock)
        scout = asyncio.run(bosses.scout_mob("KidViztrex", "KidViztrex"))
        self.assertFalse(scout["allow_engage"])
        self.assertEqual(scout["block_reason"], "non_mob_entity")

        hunting = HuntingManager(self.db, gate, wall_clock=self.wall)
        self.assertTrue(hunting.is_excluded_mob("KidViztrex", {})[0])
        self.assertTrue(hunting.is_excluded_mob("newbie message board", {})[0])
        self.assertTrue(hunting.is_excluded_mob("Cartobot", {})[0])

        # Interleaved player emote and inventory header do NOT become room titles
        look_lines = [
            "Kid nods solemnly.",
            "You are carrying(3/5):",
            "Underground Hideout",
            "This room is fairly cramped, about ten feet wide on all sides.",
            "Exits: south west up down northeast southwest",
            "A fancy stone fountain spouts water here.",
            "A newbie message board sits on the side of the cave.",
            "A delicious fig lies here.",
            "KidViztrex is standing here.",
            "A hobgoblin scout is standing here.",
        ]
        parsed = parse_look_block(look_lines, fallback_area="Hobgoblin Keep")
        self.assertEqual(parsed.title, "Underground Hideout")
        self.assertEqual(len(parsed.mobs_seen), 1)
        self.assertIn("hobgoblin scout", parsed.mobs_seen[0].lower())

        # Ankheg ambush breaks through floor -> mob_arrival; delicious fig -> NOT mob_arrival
        sp = StreamParser()
        ev_ank = sp.feed_line("An ankheg breaks through the floor!")[0]
        self.assertEqual(ev_ank.kind, "combat_arrival")
        self.assertIn("ankheg", ev_ank.data["mob"].lower())

        ev_fig = sp.feed_line("A delicious fig suddenly appears.")[0]
        self.assertNotEqual(ev_fig.kind, "mob_arrival")

    # 4. Carry limit (4/5) loop fix, backoff, & wear restrictions
    def test_carry_limit_4_of_5_does_not_loop_and_wear_restrictions(self) -> None:
        gate = CommandGate(self.db, ScriptedTransport({}), clock=self.clock)
        surv = SurvivalPlanner(self.db, gate, clock=self.clock, wall_clock=self.wall)
        eq = EquipmentManager(self.db, gate, surv, clock=self.clock)
        skills = SkillsManager(self.db, gate, surv)
        combat = CombatEngine(self.db, gate, surv, clock=self.clock)
        planner = TaskPlanner(self.db, surv, combat, skills, eq)

        self.db.update_character_vitals(
            char_name="Loriska",
            class_name="Cleric",
            level=3,
            hp_cur=56,
            hp_max=56,
            resource_cur=140,
            resource_max=140,
            resource_type="mana",
            mv_cur=220,
            mv_max=220,
            carrying_max=5,
            inventory_count=4,
            room_vnum=1716,
            room_title="Underground Hideout",
            room_area="Hobgoblin Keep",
            room_key="1716::Underground Hideout::Hobgoblin Keep",
        )
        # 4/5 with carrying_max=5 must NOT trigger manage_carry loop!
        task_4 = planner.plan_next_task(self.db.get_character_state())
        self.assertTrue(
            task_4.metadata.get("action") != "manage_carry",
            f"Planner looped manage_carry on 4/5: {task_4}",
        )

        # At 5/5 with only protected items, manage_carry_and_weight sets backoff so planner stops spinning
        self.db.update_character_vitals(carrying_max=5, inventory_count=5)
        inv_5 = [
            "You are carrying (5/5 items, 12 lbs / 100 max lbs):",
            "a recall scroll",
            "a brass key",
            "a loaf of bread",
            "a waterskin",
            "a healing potion",
        ]
        res_5 = asyncio.run(eq.manage_carry_and_weight(inventory_lines=inv_5))
        self.assertFalse(res_5["action_taken"])
        self.assertTrue(eq.is_carry_backoff_active())
        task_5_after = planner.plan_next_task(self.db.get_character_state())
        self.assertNotEqual(task_5_after.metadata.get("action"), "manage_carry")

        # Permanent wear restrictions (level & layer conflict)
        lvl_reason = eq._extract_wear_restriction_reason(["You must be level 6 to use this object."])
        self.assertIsNotNone(lvl_reason)
        self.assertTrue(str(lvl_reason).startswith("level:"))
        layer_reason = eq._extract_wear_restriction_reason(["It won't fit overtop of your leather vest."])
        self.assertIsNotNone(layer_reason)
        self.assertTrue(str(layer_reason).startswith("layer_conflict:"))

    # 5. Oleidon single-lesson cap & practice percentage verification
    def test_oleidon_single_lesson_verifies_gain_and_marks_trainer_capped(self) -> None:
        self.db.update_character_vitals(
            char_name="Loriska",
            class_name="Cleric",
            level=3,
            practice_points=3,
            room_vnum=1729,
            room_title="Training Room",
            room_area="Hobgoblin Keep",
            room_key="1729::Training Room::Hobgoblin Keep",
        )
        self.db.upsert_room(
            1729,
            "Training Room",
            "Hobgoblin Keep",
            description="Oleidon, the skills master, awaits apprentices here.",
            exits_raw="east",
            mobs_seen=["Oleidon, the skills master, stands here pondering higher existance."],
        )
        self.db.upsert_skill("Cleric", "Spell", 1, "cure light", 75)
        self.db.upsert_character_skill(
            char_name="Loriska",
            class_name="Cleric",
            skill_type="spell",
            skill_name="cure light",
            unlocked_level=1,
            current_pct=0,
            adept_pct=75,
            category="cleric",
        )

        oleidon_calls: list[str] = []

        async def oleidon_transport(cmd: str) -> list[str]:
            oleidon_calls.append(cmd)
            low = cmd.strip().lower()
            if low == "help practice":
                return [
                    "PRACTICE",
                    "Syntax: practice <skill|spell>",
                    "Improves unlocked skills/spells up to trainer cap.",
                ]
            if low == "practice cure light":
                return [
                    "You practice cure light.",
                    "Oleidon, the skills master tells you. 'You'll have to practice it on your own now...'",
                ]
            if low == "practice":
                if any(c.strip().lower() == "practice cure light" for c in oleidon_calls):
                    return [
                        "[SPELLS]",
                        "cure light           20%",
                        "You have 2 practice sessions left.",
                    ]
                return [
                    "[SPELLS]",
                    "cure light            0%",
                    "You have 3 practice sessions left.",
                ]
            return [f"Executed {cmd}"]

        gate = CommandGate(self.db, oleidon_transport, clock=self.clock)
        surv = SurvivalPlanner(self.db, gate, clock=self.clock, wall_clock=self.wall)
        skills = SkillsManager(self.db, gate, surv)
        out = asyncio.run(skills.train_unlocked_skills())

        # Must BOTH verify 20% gain AND mark trainer_capped=1 so it doesn't loop
        sk = self.db.get_character_skill_record("Loriska", "Cleric", "cure light")
        self.assertIsNotNone(sk)
        assert sk is not None
        self.assertEqual(int(sk["current_pct"]), 20)
        self.assertEqual(int(sk["trainer_capped"]), 1)
        self.assertEqual(out["practice_points"], 2)
        self.assertEqual([cmd for cmd in oleidon_calls if "practice cure light" in cmd], ["practice cure light"])

    # 6. Combat style gating, stun/incap, death fade, damage verbs, negative score HP, cooking heart
    def test_combat_style_stun_incap_death_verbs_score_and_cook_heart(self) -> None:
        parser = StreamParser()

        # Death fade & damage verbs
        ev_death = parser.feed_line("...Everything begins to fade to black.")[0]
        self.assertEqual(ev_death.kind, "combat_death")

        for hit_line, expected_kind in (
            ("an ankheg _traumatizes_ you!", "combat_incoming"),
            ("A hobgoblin _cleaves_ you!", "combat_incoming"),
            ("Your stab jars a goblin guard!", "combat_outgoing"),
            ("Your stab lacerates a goblin guard!", "combat_outgoing"),
            ("A drunken hobgoblin rends you!", "combat_incoming"),
        ):
            ev_hit = parser.feed_line(hit_line)[0]
            self.assertEqual(ev_hit.kind, expected_kind, f"Failed to parse hit: {hit_line}")

        # Contraction & concentration/stun/style failure patterns in CommandGate
        for idx, (cmd_name, line, expect_kind) in enumerate(
            (
                ("cast 'cause light' hobgoblin", "Something distracts you, and you lose your concentration.", "concentration_lost"),
                ("cast 'cause light' hobgoblin", "This round of battle is too hectic to concentrate properly.", "concentration_lost"),
                ("cast 'cause light' hobgoblin", "You get a mental block mid-way through the casting.", "lag_detected"),
                ("style evasive", "You nearly trip in a lame attempt to adopt an evasive fighting style.", "lag_detected"),
                ("kill hobgoblin", "They're not here.", "failed"),
                ("kill hobgoblin", "You are hurt far too bad for that.", "failed"),
                ("kill hobgoblin", "You are too stunned to do that.", "failed"),
                ("cast 'cause light' hobgoblin", "This fighting style is too demanding for that!", "failed"),
            )
        ):
            t_gate = CommandGate(self.db, ScriptedTransport({cmd_name: [line]}), clock=self.clock)
            res = asyncio.run(t_gate.send(cmd_name, cooldown_key=f"forensic_chk_{idx}", respect_cooldown=False))
            if expect_kind == "concentration_lost":
                self.assertTrue(res.concentration_lost, f"Expected concentration_lost for '{line}': {res}")
            elif expect_kind == "lag_detected":
                self.assertTrue(res.lag_detected, f"Expected lag_detected for '{line}': {res}")
            else:
                self.assertEqual(res.outcome, "failed", f"Expected failed for '{line}': {res}")
        gate = CommandGate(self.db, ScriptedTransport({}), clock=self.clock)

        # SuppliesManager negative HP score parsing
        sup = SuppliesManager(self.db, gate, wall_clock=self.wall)
        stats = sup.parse_score_stats(
            [
                "Name: Loriska   Class: Cleric   Level: 3",
                "Hitpoints: -4 / 56   Mana: 56 / 140   Move: 184 / 230",
            ]
        )
        self.assertEqual(stats["hp_cur"], -4)
        self.assertEqual(stats["hp_max"], 56)

        # CombatEngine switches to evasive when Style:S blocks spellcasting & pauses on incap
        self.db.upsert_help_topic(
            primary_keyword="STYLE",
            min_level=0,
            aliases=["STYLE"],
            keywords_raw="STYLE",
            body_raw_ansi="STYLE\nSyntax: style <standard|evasive|aggressive>\n",
            body_plain="STYLE\nSyntax: style <standard|evasive|aggressive>\n",
        )
        self.db.update_character_vitals(
            char_name="Loriska",
            class_name="Cleric",
            level=3,
            hp_cur=45,
            hp_max=56,
            resource_cur=100,
            resource_max=140,
            resource_type="mana",
            combat_style="standard",
            in_combat=1,
        )
        ctransport = ScriptedTransport(
            {
                "cast 'cause light' hobgoblin": ["This fighting style is too demanding for that!"],
                "style evasive": ["You adopt an evasive fighting style."],
                "kill hobgoblin": ["Your stab decimates a hobgoblin!"],
            }
        )
        cgate = CommandGate(self.db, ctransport, clock=self.clock)
        csurv = SurvivalPlanner(self.db, cgate, clock=self.clock, wall_clock=self.wall)
        combat = CombatEngine(self.db, cgate, csurv, clock=self.clock)
        actions = [
            CombatActionSpec(command_template="cast 'cause light' {target}", cooldown_key="cause_light", skill_name="cause light"),
            CombatActionSpec(command_template="kill {target}", cooldown_key="kill"),
        ]
        turn_res = asyncio.run(combat.run_combat_step("hobgoblin", actions, mob_name="a hobgoblin"))
        self.assertIn("style evasive", ctransport.sent)
        self.assertEqual(turn_res["action"], "kill hobgoblin")

        # Incapacitated failure pauses rather than blacklisting mob
        incap_transport = ScriptedTransport(
            {"kill hobgoblin": ["You are hurt far too bad for that."]}
        )
        igate = CommandGate(self.db, incap_transport, clock=self.clock)
        isurv = SurvivalPlanner(self.db, igate, clock=self.clock, wall_clock=self.wall)
        icombat = CombatEngine(self.db, igate, isurv, clock=self.clock)
        incap_res = asyncio.run(
            icombat.run_combat_step(
                "hobgoblin",
                [CombatActionSpec(command_template="kill {target}", cooldown_key="kill")],
                mob_name="a hobgoblin",
            )
        )
        self.assertEqual(incap_res["outcome"], "incapacitated_or_stunned")

        # SurvivalPlanner cooks burnt heart at #1716 magical fire and eats via `eat heart`
        cook_calls: list[str] = []

        async def cook_transport(cmd: str) -> list[str]:
            cook_calls.append(cmd)
            low = cmd.strip().lower()
            if low == "get heart":
                return ["You get the heart of a hobgoblin."]
            if low == "cook heart":
                return ["the heart of a hobgoblin catches on fire burning it to a crisp!"]
            if low == "inventory":
                if any(c.startswith("cook ") for c in cook_calls):
                    return ["You are carrying(1/5):", "a burnt heart"]
                return ["You are carrying(1/5):", "the heart of a hobgoblin"]
            if low == "eat heart":
                return ["You savagely devour a burnt heart!"]
            return ["Ok."]

        f_gate = CommandGate(self.db, cook_transport, clock=self.clock)
        f_surv = SurvivalPlanner(self.db, f_gate, clock=self.clock, wall_clock=self.wall)
        eat_res = asyncio.run(
            f_surv.satisfy_hunger(
                inventory_lines=[],
                room_lines=["the heart of a hobgoblin is lying here."],
                allow_remote_resupply=False,
            )
        )
        self.assertTrue(eat_res.satisfied)
        self.assertEqual(eat_res.source_used, "cooked_body_part")
        self.assertIn("eat heart", eat_res.commands_tried)

    # 7. Empirical knowledge seeding (idempotent, corroborated, excludes Kid kindness heal)
    def test_empirical_knowledge_seed_idempotent_and_excludes_kid_heal(self) -> None:
        km = KnowledgeManager(self.db, clock=self.wall)
        first = seed_empirical_log_knowledge(km, observed_at_utc=self.wall())
        self.assertEqual(first["seed_version"], EMPIRICAL_KNOWLEDGE_SEED_VERSION)
        self.assertEqual(first["seed_count"], len(EMPIRICAL_2026_12_05_SEEDS))
        self.assertEqual(first["claims_created"], len(EMPIRICAL_2026_12_05_SEEDS))
        self.assertEqual(first["claims_unchanged"], 0)

        # Re-running is strictly idempotent
        second = km.seed_empirical_knowledge(observed_at_utc=self.wall())
        self.assertEqual(second["claims_created"], 0)
        self.assertEqual(second["claims_unchanged"], len(EMPIRICAL_2026_12_05_SEEDS))
        self.assertEqual(second["claim_ids"], first["claim_ids"])

        # All empirical claims are corroborated and include 2026-12-05 log provenance; none mention Kid scroll heal
        all_emp = km.query_claims(source_type="empirical", include_evidence=True, limit=100)
        self.assertEqual(len(all_emp), len(EMPIRICAL_2026_12_05_SEEDS))
        for claim in all_emp:
            self.assertEqual(claim["verification_status"], "corroborated")
            self.assertGreaterEqual(len(claim["evidence"]), 2)
            blob = f"{claim['subject']} {claim['claim_summary']} {claim['source_text']}".lower()
            self.assertNotIn("kid", blob)
            self.assertNotIn("warm feeling", blob)

    # 8. Live 2026-12-06 regression: wrapped prompt + unsolicited Hilorex spell must not corrupt room_title/room_key
    def test_wrapped_prompt_and_unsolicited_npc_spell_do_not_corrupt_look_capture(self) -> None:
        from dod_bot_pkg.login import LoginState

        brain = self._make_brain()
        try:
            brain.kill_switch_active = False
            brain.login.state = LoginState.LOGGED_IN
            brain._bridge_send_raw = lambda _pkt: None  # type: ignore[method-assign]
            brain.is_transport_connected = lambda: True  # type: ignore[method-assign]
            brain.is_bridge_connected = lambda: True  # type: ignore[method-assign]
            brain.capture_idle_timeout = 3.0
            brain.capture_post_line_idle_timeout = 0.5

            # Seed existing valid room + pre-existing corrupted phantom room from earlier run
            brain.db.upsert_room(
                1716,
                "Underground Hideout",
                "Hobgoblin Keep",
                description="Cramped rock cave.",
                exits_raw="Exits: south west up down northeast southwest",
                visited=True,
            )
            phantom_key = brain.db.upsert_room(
                1716,
                "The Avatar of Hilorex utters the word 'piyart'.",
                "Hobgoblin Keep",
                description="",
                exits_raw="",
                visited=True,
            )
            brain.db.update_character_vitals(
                char_name="Loriska",
                class_name="Cleric",
                level=5,
                room_vnum=1716,
                room_title="The Avatar of Hilorex utters the word 'piyart'.",
                room_area="Hobgoblin Keep",
                room_key=phantom_key,
            )

            sent_cmds: list[str] = []

            async def _fake_send(cmd: str) -> None:
                sent_cmds.append(cmd)

            brain._send_transport_command = _fake_send  # type: ignore[method-assign]

            async def _run() -> str | None:
                sync_task = asyncio.create_task(brain.mapper.sync_current_room(current_area="Hobgoblin Keep"))
                while "look" not in sent_cmds:
                    await asyncio.sleep(0.005)
                # Exact 2026-12-06 live sequence: unsolicited spell + wrapped prompt ] \n>Underground Hideout + look body + final prompt
                for ln in (
                    "The Avatar of Hilorex utters the word 'piyart'.",
                    "[BOT|64/64hp 146/146m 0/15bp 240/240mv evil 48724/45026 day Room:<#1716>  Style:E Flags:] ",
                    ">Underground Hideout",
                    "This room is fairly cramped, about ten feet wide on all sides.",
                    "Exits: south west up down northeast southwest",
                    "A fancy stone fountain spouts water here.",
                    "A magical fire burns brightly.",
                    "The magical fire crackles.",
                    "The Avatar of the ancient mage, Hilorex, overlooks the events of the Keep.",
                    "[BOT|64/64hp 146/146m 0/15bp 240/240mv evil 48724/45026 day Room:<#1716>  Style:E Flags:] >",
                ):
                    brain.on_incoming_line(
                        ln,
                        ln,
                        is_prompt_hint=(ln.startswith("[BOT|") and ln.rstrip().endswith("]")),
                    )
                return await asyncio.wait_for(sync_task, timeout=2.0)

            rk = asyncio.run(_run())
            self.assertEqual(rk, "1716::Underground Hideout::Hobgoblin Keep")
            st = brain.db.get_character_state()
            self.assertEqual(st["room_title"], "Underground Hideout")
            self.assertEqual(st["room_key"], "1716::Underground Hideout::Hobgoblin Keep")
            # Phantom row was purged on clean sync
            self.assertIsNone(brain.db.get_room(phantom_key))
            # Neither singular utterance nor magical fire crackles logged as unknown_lines
            unk_texts = [
                r["plain_text"]
                for r in brain.db.conn.execute("SELECT plain_text FROM unknown_lines").fetchall()
            ]
            self.assertNotIn("The Avatar of Hilorex utters the word 'piyart'.", unk_texts)
            self.assertNotIn("The magical fire crackles.", unk_texts)
        finally:
            brain.db.close()

    def test_unusable_ambient_look_never_overwrites_room_and_needs_review_quest_not_requeued(self) -> None:
        from dod_bot_pkg.quests import QuestManager

        valid_key = self.db.upsert_room(
            1716,
            "Underground Hideout",
            "Hobgoblin Keep",
            description="Cramped rock cave.",
            exits_raw="Exits: south west up down northeast southwest",
            visited=True,
        )
        self.db.update_character_vitals(
            level=5,
            room_vnum=1716,
            room_title="Underground Hideout",
            room_area="Hobgoblin Keep",
            room_key=valid_key,
        )

        # Even if both look and retry only return ambient/heal text, mapper must preserve valid room_key
        ambient_transport = ScriptedTransport(
            {
                "look": [
                    "The Avatar of Hilorex utters the word 'piyart'.",
                    "Your serious wounds mend and your pain ebbs away.",
                    "The magical fire crackles.",
                ]
            }
        )
        gate = CommandGate(self.db, ambient_transport, clock=self.clock)
        mapper = WorldMapper(self.db, gate, mirror_to_mudlet=False, clock=self.clock)
        mapper.current_room_key = valid_key
        rk = asyncio.run(mapper.sync_current_room("Hobgoblin Keep"))
        self.assertEqual(rk, valid_key)
        st = self.db.get_character_state()
        self.assertEqual(st["room_title"], "Underground Hideout")
        self.assertEqual(st["room_key"], valid_key)
        self.assertEqual(len(self.db.get_rooms_by_vnum(1716)), 1)

        # Catalog quest already marked needs_review must NOT be reset to pending by plan_catalog_quest
        self.db.upsert_quest_catalog_entry(
            title="Hobgoblin Keep Quest",
            keyword="hobgoblin keep quest",
            story_text="Explore the Hobgoblin Keep depths.",
            suggested_level=4,
            difficulty="Easy",
            quest_points_rating="Fair",
            mobiles_rating="Easy",
            puzzle_rating="Easy",
            puzzle_note="",
            overall_rating="Good",
            equipment_rating="Fair",
            equipment_note="",
            raw_text="Suggested Level: 4",
            puzzle_type="none",
            puzzle_solvable=True,
            linked_areas=["Hobgoblin Keep"],
        )
        qe = QuestManager(self.db, gate, SurvivalPlanner(self.db, gate, clock=self.clock), wall_clock=self.wall)
        cat_entry = self.db.get_quest_catalog_entry("Hobgoblin Keep Quest")
        assert cat_entry is not None
        planned = qe.plan_catalog_quest(cat_entry, player_state=st)
        self.assertIsNotNone(planned)
        self.db.mark_quest_needs_review("Hobgoblin Keep Quest", "visit_destination_unreachable")
        self.assertIsNone(qe.choose_best_catalog_quest(st))
        self.assertIsNone(qe.plan_catalog_quest(cat_entry, player_state=st))
        q_row = self.db.get_quest("Hobgoblin Keep Quest")
        assert q_row is not None
        self.assertEqual(q_row["status"], "needs_review")

    def test_auto_stand_before_movement_proactive_sleeping_reactive_and_kill_switch(self) -> None:
        r_hide = self.db.upsert_room(
            1716,
            "Underground Hideout",
            "Hobgoblin Keep",
            description="Cramped rock cave.",
            exits_raw="Exits: south west up down northeast southwest",
            visited=True,
        )
        r_west = self.db.upsert_room(
            1717,
            "West Corridor",
            "Hobgoblin Keep",
            description="Damp corridor.",
            exits_raw="Exits: east",
            visited=True,
        )
        self.db.upsert_room_exit(r_hide, "west", to_room_key=r_west, to_vnum=1717, verified=True)

        # 1) Proactive stand when score/character_state says resting
        self.db.update_character_vitals(
            char_name="Loriska",
            class_name="Cleric",
            level=5,
            position="resting",
            room_vnum=1716,
            room_title="Underground Hideout",
            room_area="Hobgoblin Keep",
            room_key=r_hide,
            prompt_has_vnum=1,
            prompt_verified=1,
        )
        sent: list[str] = []
        stopped = False

        async def _tx(cmd: str) -> list[str]:
            sent.append(cmd)
            if cmd == "stand":
                return ["You gather yourself and stand up."]
            if cmd == "wake":
                return ["You wake up."]
            if cmd == "west":
                self.db.update_character_vitals(room_vnum=1717)
                return [
                    "West Corridor",
                    "Damp corridor.",
                    "[Exits: east]",
                    "[BOT|64/64hp 146/146m 0/15bp 239/240mv evil 48724/45026 day Room:<#1717>  Style:E Flags:] >",
                ]
            return ["Ok."]

        gate = CommandGate(self.db, _tx, is_stopped=lambda: stopped, clock=self.clock, wall_clock=self.wall)
        mapper = WorldMapper(self.db, gate, is_stopped=lambda: stopped, mirror_to_mudlet=False, clock=self.clock, wall_clock=self.wall)
        mapper.current_room_key = r_hide

        ok_m, new_rk = asyncio.run(mapper.step_move("west", expected_to_key=r_west))
        self.assertTrue(ok_m)
        self.assertEqual(new_rk, r_west)
        self.assertEqual(sent, ["stand", "west"])
        self.assertEqual(self.db.get_character_state().get("position"), "standing")

        # 2) Proactive wake + stand when sleeping
        sent.clear()
        self.db.update_character_vitals(position="sleeping", room_vnum=1716, room_key=r_hide)
        mapper.current_room_key = r_hide
        ok_sleep, new_rk2 = asyncio.run(mapper.step_move("west", expected_to_key=r_west))
        self.assertTrue(ok_sleep)
        self.assertEqual(new_rk2, r_west)
        self.assertEqual(sent, ["wake", "stand", "west"])
        self.assertEqual(self.db.get_character_state().get("position"), "standing")

        # 3) Reactive recovery when position was unknown (None) and MUD replies 'Nah... You feel too relaxed...'
        sent3: list[str] = []
        relaxed_once = True

        async def _tx_reactive(cmd: str) -> list[str]:
            nonlocal relaxed_once
            sent3.append(cmd)
            if cmd == "west" and relaxed_once:
                relaxed_once = False
                return ["Nah... You feel too relaxed..."]
            if cmd == "stand":
                return ["You stand up."]
            if cmd == "west":
                self.db.update_character_vitals(room_vnum=1717)
                return [
                    "West Corridor",
                    "Damp corridor.",
                    "[Exits: east]",
                ]
            return ["Ok."]

        self.db.update_character_vitals(position=None, room_vnum=1716, room_key=r_hide)
        gate3 = CommandGate(self.db, _tx_reactive, is_stopped=lambda: False, clock=self.clock, wall_clock=self.wall)
        mapper3 = WorldMapper(self.db, gate3, is_stopped=lambda: False, mirror_to_mudlet=False, clock=self.clock, wall_clock=self.wall)
        mapper3.current_room_key = r_hide
        ok_react, rk_react = asyncio.run(mapper3.step_move("west", expected_to_key=r_west))
        self.assertTrue(ok_react)
        self.assertEqual(rk_react, r_west)
        self.assertEqual(sent3, ["west", "stand", "west"])
        self.assertEqual(self.db.get_character_state().get("position"), "standing")
        ex_after = self.db.get_room_exit(r_hide, "west")
        assert ex_after is not None
        self.assertIsNone(ex_after.get("failure_category"))

        # 4) Kill switch engaged prevents stand or movement entirely
        sent4: list[str] = []
        stopped = True
        self.db.update_character_vitals(position="resting", room_vnum=1716, room_key=r_hide)
        gate4 = CommandGate(self.db, lambda c: _tx(c) if not sent4.append(c) else _tx(c), is_stopped=lambda: stopped, clock=self.clock, wall_clock=self.wall)
        mapper4 = WorldMapper(self.db, gate4, is_stopped=lambda: stopped, mirror_to_mudlet=False, clock=self.clock, wall_clock=self.wall)
        mapper4.current_room_key = r_hide
        ok_stop, rk_stop = asyncio.run(mapper4.step_move("west", expected_to_key=r_west))
        self.assertFalse(ok_stop)
        self.assertIsNone(rk_stop)
        self.assertEqual(sent4, [])

    def test_brain_tracks_passive_position_transitions_excluding_help_and_chat(self) -> None:
        from dod_bot_pkg.brain import BotBrain, _PendingCapture
        from dod_bot_pkg.config import BotConfig
        from dod_bot_pkg.login import LoginState

        tmp_brain = tempfile.TemporaryDirectory()
        cfg = BotConfig(db_path=Path(tmp_brain.name) / "pos.db", mud_host="127.0.0.1", mud_port=4000)
        brain = BotBrain(cfg)
        try:
            brain.login.state = LoginState.LOGGED_IN
            brain.on_incoming_line("You sit down and rest.", "You sit down and rest.")
            self.assertEqual(brain.db.get_character_state().get("position"), "resting")

            # Public chat or help text must NOT spoof character position
            brain.on_incoming_line("Player chats 'You stand up.'", "Player chats 'You stand up.'")
            self.assertEqual(brain.db.get_character_state().get("position"), "resting")

            brain._pending_capture = _PendingCapture(command="help rest")
            brain.on_incoming_line("You go to sleep.", "You go to sleep.")
            brain._pending_capture = None
            self.assertEqual(brain.db.get_character_state().get("position"), "resting")

            brain.on_incoming_line("You gather yourself and stand up.", "You gather yourself and stand up.")
            self.assertEqual(brain.db.get_character_state().get("position"), "standing")

            brain.on_incoming_line("Nah... You feel too relaxed...", "Nah... You feel too relaxed...")
            self.assertEqual(brain.db.get_character_state().get("position"), "resting")

            brain.on_incoming_line("You go to sleep.", "You go to sleep.")
            self.assertEqual(brain.db.get_character_state().get("position"), "sleeping")
        finally:
            brain.db.close()
            tmp_brain.cleanup()


if __name__ == "__main__":
    unittest.main()
