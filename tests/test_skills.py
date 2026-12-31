import asyncio
import tempfile
import unittest
from pathlib import Path

from dod_bot_pkg.combat import CombatEngine
from dod_bot_pkg.command_gate import CommandGate
from dod_bot_pkg.db import BotDatabase
from dod_bot_pkg.mapper import WorldMapper
from dod_bot_pkg.skills import SkillsManager
from dod_bot_pkg.survival import SurvivalPlanner


class FakeClock:
    def __init__(self, t: float = 2000.0) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t

    def advance(self, sec: float) -> None:
        self.t += sec


class TestSkillsManager(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = BotDatabase(Path(self.tmp.name) / "skills.db")
        self.clock = FakeClock()

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def test_combat_rotation_ignores_other_characters_phase2c_rounds(self) -> None:
        async def noop(_cmd: str) -> list[str]:
            return []

        gate = CommandGate(self.db, noop, clock=self.clock)
        surv = SurvivalPlanner(self.db, gate, clock=self.clock)
        mgr = SkillsManager(self.db, gate, surv)

        self.db.update_character_vitals(char_name="Kael", class_name="Warrior", level=12)
        self.db.switch_active_character_snapshot("Doran")
        self.db.update_character_vitals(char_name="Doran", class_name="Warrior", level=30)
        encounter_id = self.db.record_mob_encounter(
            mob_name="a training dummy", outcome="victory", player_level=30,
            damage_taken=0, xp_gained=100, area="Training Grounds",
        )
        round_id = self.db.record_combat_round(
            encounter_id=encounter_id, encounter_uid="doran-training-1", round_num=1,
            res_delta=-10, explicit_outgoing_dmg=50, confounded=False, duration_sec=4.0,
        )
        self.db.record_combat_round_event(
            encounter_id=encounter_id, encounter_uid="doran-training-1",
            round_id=round_id, round_num=1, category="player_damage_dealt",
            event_kind="outgoing", attack="fireball", amount=50, amount_known=True,
        )

        self.assertIn("fireball", mgr._compute_combat_log_skill_stats("Warrior"))
        self.db.switch_active_character_snapshot("Kael")
        self.db.update_character_vitals(char_name="Kael", class_name="Warrior", level=12)
        self.assertEqual(mgr._compute_combat_log_skill_stats("Warrior"), {})

    def test_replay_skill_unlock_travels_to_trainer_reads_help_and_spends_in_priority_order(self) -> None:
        # Build verified map without any hardcoded location in code:
        # 1716 (Temple Square) -north-> 1720 (Arcane Street) -east-> 1721 (Mage Academy)
        r_start = self.db.upsert_room(1716, "Temple Square", "Midgaard")
        r_mid = self.db.upsert_room(1720, "Arcane Street", "Midgaard")
        r_trainer = self.db.upsert_room(
            1721,
            "The Mage Academy",
            "Midgaard",
            description="Eldrin the Guildmaster awaits Mage apprentices seeking to train.",
            mobs_seen=["Eldrin the Guildmaster"],
        )
        self.db.upsert_room_exit(r_start, "north", to_room_key=r_mid, to_vnum=1720, verified=True)
        self.db.upsert_room_exit(r_mid, "east", to_room_key=r_trainer, to_vnum=1721, verified=True)

        self.db.update_character_vitals(
            char_name="Lyra",
            race="Elf",
            class_name="Mage",
            level=10,
            hp_cur=250,
            hp_max=250,
            resource_type="m",
            resource_cur=350,
            resource_max=350,
            room_vnum=1716,
            room_title="Temple Square",
            room_area="Midgaard",
            room_key=r_start,
        )

        # Seed slist skills unlocked up to level 12 across all 3 categories
        self.db.upsert_skill("Mage", "Spell", 2, "create food", 95)
        self.db.upsert_skill("Mage", "Spell", 5, "word of recall", 95)
        self.db.upsert_skill("Mage", "Spell", 3, "armor", 95)
        self.db.upsert_skill("Mage", "Spell", 12, "fireball", 95)
        self.db.upsert_skill("Mage", "Spell", 10, "identify", 95)

        practice_sessions = 5
        skill_pcts = {
            "create food": 75,
            "word of recall": 75,
            "armor": 75,
            "fireball": 0,
            "identify": 75,
        }
        sent: list[str] = []
        cur_vnum = 1716

        async def transport(cmd: str) -> list[str]:
            nonlocal practice_sessions, cur_vnum
            sent.append(cmd)
            if cmd == "help practice":
                return [
                    "Syntax: practice",
                    "Syntax: practice <skill>",
                    "Visit your class guildmaster to train unlocked skills.",
                ]
            if cmd == "help mage":
                return [
                    "Mages study the arcane arts in The Mage Academy under Eldrin the Guildmaster.",
                ]
            if cmd == "help fireball":
                return ["Syntax: cast 'fireball' <target>", "Cost: 20 mana. Deals heavy fire damage."]
            if cmd == "north":
                cur_vnum = 1720
                self.db.update_character_vitals(room_vnum=1720, room_key=r_mid)
                return ["Arcane Street", "A quiet lane.", "[Exits: east south]"]
            if cmd == "east":
                cur_vnum = 1721
                self.db.update_character_vitals(room_vnum=1721, room_key=r_trainer)
                return [
                    "The Mage Academy",
                    "Eldrin the Guildmaster awaits apprentices here.",
                    "[Exits: west]",
                ]
            if cmd == "practice":
                return [
                    f"create food          {skill_pcts['create food']}%   word of recall       {skill_pcts['word of recall']}%",
                    f"armor                {skill_pcts['armor']}%   fireball             {skill_pcts['fireball']}%",
                    f"identify             {skill_pcts['identify']}%",
                    "Strange arcane static line XYZ!",
                    f"You have {practice_sessions} practice sessions left.",
                ]
            if cmd.startswith("practice "):
                sk = cmd[len("practice "):].strip().lower()
                if practice_sessions <= 0:
                    return ["You have no practice sessions left."]
                if sk in skill_pcts:
                    if skill_pcts[sk] >= 95:
                        return ["You are already learned at that."]
                    skill_pcts[sk] = min(95, skill_pcts[sk] + 20)
                    practice_sessions -= 1
                    self.db.update_character_vitals(practice_points=practice_sessions)
                    return [
                        f"You practice {sk} ({skill_pcts[sk]}%).",
                        f"You have {practice_sessions} practice sessions left.",
                    ]
            return []

        gate = CommandGate(self.db, transport, clock=self.clock)
        surv = SurvivalPlanner(self.db, gate, clock=self.clock)
        mapper = WorldMapper(self.db, gate, mirror_to_mudlet=False)
        mgr = SkillsManager(self.db, gate, surv)

        # Replay level-up log unlocking level-12 fireball
        saved_log = [
            "a swamp eel is DEAD!!",
            "You receive 600 experience points.",
            "You raise a level!! Welcome to level 12.",
        ]
        res = asyncio.run(mgr.handle_game_lines_and_train(saved_log, mapper=mapper))

        self.assertTrue(res["triggered"])
        self.assertEqual(self.db.get_character_state()["level"], 12)
        self.assertEqual(res["trainer_room"], r_trainer)
        # Must read help practice BEFORE sending practice
        self.assertIn("help practice", sent)
        self.assertIn("practice", sent)
        self.assertLess(sent.index("help practice"), sent.index("practice"))
        # Must travel along verified path north -> east
        self.assertIn("north", sent)
        self.assertIn("east", sent)
        # Priority order: survival/recovery first (create food, word of recall) before combat (armor, fireball) before utility (identify)
        practiced_order = [c[len("practice "):] for c in sent if c.startswith("practice ")]
        self.assertGreaterEqual(len(practiced_order), 4)
        self.assertEqual(practiced_order[0], "create food")
        self.assertEqual(practiced_order[1], "word of recall")
        self.assertIn("armor", practiced_order[2:4])
        self.assertIn("fireball", practiced_order[2:5])
        # Utility ('identify') must come after survival & combat if reached
        if "identify" in practiced_order:
            self.assertGreater(practiced_order.index("identify"), practiced_order.index("word of recall"))

        # Practice points tracked cleanly
        self.assertEqual(self.db.get_character_state()["practice_points"], 0)

        # Unknown line in `practice` output logged to unknown_lines
        unk = self.db.conn.execute(
            "SELECT plain_text FROM unknown_lines WHERE context_mode = 'skills_practice'"
        ).fetchall()
        self.assertTrue(any("Strange arcane static line XYZ!" in r["plain_text"] for r in unk))

        # Re-planned combat rotation should include unlocked fireball and pre-fight armor
        plan = mgr.build_combat_rotation()
        self.assertIn("cast 'armor'", plan.pre_combat_buffs)
        self.assertTrue(any("fireball" in spec.command_template for spec in plan.combat_actions))

    def test_bp_limited_rotation_never_breaches_safety_buffer_for_vampire_demon(self) -> None:
        self.db.update_character_vitals(
            char_name="Malakor",
            race="Demon",
            class_name="Demon",
            level=25,
            hp_cur=800,
            hp_max=800,
            resource_type="bp",
            resource_cur=30,
            resource_max=100,
        )
        # Expensive 25bp spell (30 - 25 = 5 <= 15 buffer -> MUST be excluded!)
        # Moderate 8bp spell (30 - 8 = 22 > 15 buffer -> allowed!)
        # Expensive 20bp buff (30 - 20 = 10 <= 15 buffer -> MUST be excluded!)
        self.db.upsert_skill("Demon", "Spell", 20, "hellfire", 95)
        self.db.upsert_skill("Demon", "Spell", 10, "bloodburn", 95)
        self.db.upsert_skill("Demon", "Spell", 15, "demon skin", 95)
        for sk_l, sk_n in ((20, "hellfire"), (10, "bloodburn"), (15, "demon skin")):
            self.db.upsert_character_skill(
                char_name="Malakor", class_name="Demon", skill_type="Spell",
                skill_name=sk_n, unlocked_level=sk_l, current_pct=95, adept_pct=95, category="combat",
            )

        self.db.upsert_help_topic(
            "HELLFIRE", 20, ["HELLFIRE"], "HELLFIRE",
            body_plain="Cost: 25 bp. Unleashes demonic fire."
        )
        self.db.upsert_help_topic(
            "BLOODBURN", 10, ["BLOODBURN"], "BLOODBURN",
            body_plain="Cost: 8 bp. Burns enemy blood."
        )
        self.db.upsert_help_topic(
            "DEMON SKIN", 15, ["DEMON SKIN"], "DEMON SKIN",
            body_plain="Cost: 20 bp. Hardens skin."
        )

        sent: list[str] = []

        async def transport(cmd: str) -> list[str]:
            sent.append(cmd)
            if cmd.startswith("cast 'bloodburn'"):
                self.db.update_character_vitals(resource_cur=22)
                return ["Your bloodburn hits a cave troll!", "<800/800hp 22/100bp 400mv 100/500 -800 >[dusk]"]
            if cmd == "kill troll":
                return ["Your slash hits a cave troll!"]
            return []

        gate = CommandGate(self.db, transport, clock=self.clock)
        surv = SurvivalPlanner(self.db, gate, clock=self.clock, bp_safety_buffer=15)
        mgr = SkillsManager(self.db, gate, surv)
        combat = CombatEngine(self.db, gate, surv, clock=self.clock)

        plan = mgr.build_combat_rotation()
        self.assertIn("hellfire", plan.excluded_for_bp)
        self.assertIn("demon skin", plan.excluded_for_bp)
        self.assertFalse(any("hellfire" in a.command_template for a in plan.combat_actions))
        self.assertFalse(any("demon skin" in b for b in plan.pre_combat_buffs))
        self.assertTrue(any("bloodburn" in a.command_template for a in plan.combat_actions))

        # Execute combat step with planned rotation -> picks bloodburn (22 > 15) and next round falls back to kill (never breaches 15!)
        r1 = asyncio.run(combat.run_combat_step("troll", plan.combat_actions))
        self.assertIn("bloodburn", r1["action"])
        self.assertGreater(self.db.get_character_state()["resource_cur"], 15)

        # Now bp=22; bloodburn (22 - 8 = 14 <= 15) must be skipped by CombatEngine, choosing kill troll (0 bp)!
        r2 = asyncio.run(combat.run_combat_step("troll", plan.combat_actions))
        self.assertEqual(r2["action"], "kill troll")
        self.assertGreater(self.db.get_character_state()["resource_cur"], 15)

    def test_post_fight_updates_priorities_from_ttk_waste_and_xp_penalty(self) -> None:
        self.db.update_character_vitals(
            char_name="Lyra",
            class_name="Mage",
            level=20,
            hp_cur=400,
            hp_max=400,
            resource_type="m",
            resource_cur=500,
            resource_max=500,
        )
        self.db.upsert_skill("Mage", "Spell", 5, "magic missile", 95)
        self.db.upsert_skill("Mage", "Spell", 15, "fireball", 95)
        for sk_l, sk_n in ((5, "magic missile"), (15, "fireball")):
            self.db.upsert_character_skill(
                char_name="Lyra", class_name="Mage", skill_type="Spell",
                skill_name=sk_n, unlocked_level=sk_l, current_pct=95, adept_pct=95, category="combat",
            )
        self.db.upsert_help_topic("MAGIC MISSILE", 5, ["MAGIC MISSILE"], "MAGIC MISSILE", body_plain="Cost: 5 mana.")
        self.db.upsert_help_topic("FIREBALL", 15, ["FIREBALL"], "FIREBALL", body_plain="Cost: 40 mana.")

        gate = CommandGate(self.db, lambda c: asyncio.sleep(0, result=[]), clock=self.clock)
        surv = SurvivalPlanner(self.db, gate, clock=self.clock)
        mgr = SkillsManager(self.db, gate, surv)

        # Efficient fight with magic missile (fast TTK, low resource, good damage)
        mgr.record_post_fight(
            mob_name="a bog rat",
            actions=["cast 'magic missile' rat"],
            damage_dealt_events=4,
            damage_taken=10,
            resource_used=5,
            time_to_kill_sec=2.0,
            xp_gained=450,
            result="victory",
            xp_penalty_detected=False,
        )
        # Wasteful & failed fight with fireball + repeat-kill XP penalty
        mgr.record_post_fight(
            mob_name="a bog rat",
            actions=["FAILED:cast 'fireball' rat(You don't have enough mana)", "cast 'fireball' rat"],
            damage_dealt_events=1,
            damage_taken=120,
            resource_used=40,
            time_to_kill_sec=25.0,
            xp_gained=80,
            result="victory",
            xp_penalty_detected=True,
        )

        perf = {r["skill_name"]: r for r in self.db.get_skill_performance("Mage")}
        self.assertGreater(perf["magic missile"]["priority_score"], perf["fireball"]["priority_score"])
        self.assertGreaterEqual(perf["fireball"]["waste_events"], 1)
        self.assertEqual(self.db.get_kv("variety_cycle_recommended_for"), "a bog rat")

        plan = mgr.build_combat_rotation()
        self.assertIn("magic missile", plan.combat_actions[0].command_template)


    def test_class_slist_min_position_is_used_when_character_row_omits_it(self) -> None:
        self.db.update_character_vitals(
            char_name="Loriska", class_name="Cleric", level=10,
            position="fighting", in_combat=1,
        )
        self.db.upsert_skill(
            "Cleric", "Spell", 5, "create spring", 95, min_pos="standing"
        )
        self.db.upsert_character_skill(
            char_name="Loriska", class_name="Cleric", skill_type="Spell",
            skill_name="create spring", unlocked_level=5, current_pct=90,
            adept_pct=95, category="survival",
        )
        blocked = self.db.evaluate_skill_usability(
            "Cleric", "create spring", 10, char_name="Loriska"
        )
        self.assertFalse(blocked["usable"])
        self.assertEqual(blocked["reason"], "incompatible_position")
        self.assertEqual(blocked["min_pos"], "standing")

        self.db.update_character_vitals(position="standing", in_combat=0)
        allowed = self.db.evaluate_skill_usability(
            "Cleric", "create spring", 10, char_name="Loriska"
        )
        self.assertTrue(allowed["usable"])
        self.assertEqual(allowed["reason"], "usable")

    def test_unpractised_zero_pct_excluded_across_runtime_callers_and_rotation(self) -> None:
        from dod_bot_pkg.area_readiness import AreaReadinessManager
        from dod_bot_pkg.blood import BloodManager
        from dod_bot_pkg.bosses import BossEngine
        from dod_bot_pkg.catalogue import CatalogueManager
        from dod_bot_pkg.equipment import EquipmentManager

        self.db.update_character_vitals(
            char_name="Loriska",
            class_name="Cleric",
            level=15,
            hp_cur=80,
            hp_max=160,
            resource_type="m",
            resource_cur=200,
            resource_max=200,
            in_combat=0,
        )
        # Seed unlocked class abilities in `skills` WITHOUT practising them (`0%` or absent in character_skills)
        self.db.upsert_skill("Cleric", "Spell", 1, "cure light", 95)
        self.db.upsert_skill("Cleric", "Spell", 5, "cure serious", 95)
        self.db.upsert_skill("Cleric", "Spell", 1, "create food", 95)
        self.db.upsert_skill("Cleric", "Spell", 5, "create spring", 95)
        self.db.upsert_skill("Cleric", "Spell", 5, "word of recall", 95)
        self.db.upsert_skill("Cleric", "Spell", 10, "identify", 95)
        self.db.upsert_skill("Cleric", "Spell", 3, "bless", 95)
        self.db.upsert_skill("Cleric", "Spell", 9, "cure poison", 95)
        self.db.upsert_skill("Cleric", "Skill", 10, "dual wield", 95)
        self.db.upsert_skill("Cleric", "Skill", 8, "rescue", 95)
        self.db.upsert_skill("Cleric", "Skill", 5, "steal", 95)
        self.db.upsert_skill("Cleric", "Spell", 12, "flamestrike", 95)
        # Explicitly seed cure light and flamestrike at 0% in character_skills
        self.db.upsert_character_skill(
            char_name="Loriska", class_name="Cleric", skill_type="Spell",
            skill_name="cure light", unlocked_level=1, current_pct=0, adept_pct=95, category="survival",
        )
        self.db.upsert_character_skill(
            char_name="Loriska", class_name="Cleric", skill_type="Spell",
            skill_name="flamestrike", unlocked_level=12, current_pct=0, adept_pct=95, category="combat",
        )
        self.db.upsert_help_topic("FLAMESTRIKE", 12, ["FLAMESTRIKE"], "FLAMESTRIKE", body_plain="Cost: 20 mana.")
        self.db.upsert_help_topic("BLESS", 3, ["BLESS"], "BLESS", body_plain="Cost: 10 mana.")

        sent: list[str] = []

        async def transport(cmd: str) -> list[str]:
            sent.append(cmd)
            if cmd == "inventory":
                return ["You are carrying:", "  Nothing."]
            return ["Ok."]

        gate = CommandGate(self.db, transport, clock=self.clock)
        surv = SurvivalPlanner(self.db, gate, clock=self.clock)
        mgr = SkillsManager(self.db, gate, surv)
        cat = CatalogueManager(self.db, gate, surv, clock=self.clock)
        eq = EquipmentManager(self.db, gate, surv, cat, clock=self.clock)
        bosses = BossEngine(self.db, gate, surv, skills=mgr, clock=self.clock)
        combat = CombatEngine(self.db, gate, surv, cat, bosses=bosses, clock=self.clock, trusted_players={"Ally"})
        arm = AreaReadinessManager(self.db, equipment=eq, survival=surv)

        # DB usability checks distinguish unlocked vs practised
        ev_zero = self.db.evaluate_skill_usability("Cleric", "cure light", 15, char_name="Loriska")
        self.assertTrue(ev_zero["unlocked"])
        self.assertFalse(ev_zero["usable"])
        self.assertEqual(ev_zero["current_pct"], 0)
        self.assertFalse(self.db.character_has_usable_skill("Cleric", "identify", 15, char_name="Loriska"))

        # Combat rotation excludes all 0% spells/buffs
        rot = mgr.build_combat_rotation()
        self.assertIn("flamestrike", rot.excluded_unpractised)
        self.assertIn("bless", rot.excluded_unpractised)
        self.assertEqual(rot.pre_combat_buffs, [])
        self.assertFalse(any("flamestrike" in a.command_template for a in rot.combat_actions))

        # Runtime subsystems refuse 0% abilities
        self.assertFalse(cat.is_identify_capable())
        self.assertFalse(bosses.is_identify_capable())
        self.assertIsNone(bosses._find_available_heal_option())
        self.assertFalse(eq._has_dual_wield_unlocked())
        self.assertEqual(arm._available_heal_spell_casts(self.db.get_character_state()), (0, None))
        self.assertFalse(arm._has_recall_capability(self.db.get_character_state()))

        ooc_res = asyncio.run(surv.cast_best_out_of_combat_heal())
        self.assertFalse(ooc_res["healed"])
        food_res = asyncio.run(surv.satisfy_hunger(allow_remote_resupply=False, inventory_lines=["Nothing."]))
        self.assertFalse(food_res.satisfied)
        water_res = asyncio.run(surv.satisfy_thirst(inventory_lines=["Nothing."]))
        self.assertFalse(water_res.satisfied)
        self.assertFalse(any(c.startswith("cast ") for c in sent))

        # In-combat rescue/steal/debuff cure blocked at 0%
        self.db.set_kv("active_debuffs", ["poison"])
        self.db.update_character_vitals(in_combat=1)
        combat._ensure_fight("orc", "orc")
        cure_res = asyncio.run(combat.cure_debuffs_if_possible())
        self.assertFalse(cure_res["cured"])
        rescue_res = asyncio.run(combat.try_rescue_trusted_ally(ally_name="Ally"))
        self.assertFalse(rescue_res["rescued"])
        combat.active_fight = None
        self.db.update_character_vitals(in_combat=0)
        steal_res = asyncio.run(combat.try_steal_from_mob("merchant", mob_name="a merchant"))
        self.assertFalse(steal_res["stolen"])

        # Blood skills at 0% excluded for Vampire
        self.db.upsert_skill("Vampire", "Skill", 3, "feed", 95)
        self.db.upsert_character_skill(
            char_name="Dracul", class_name="Vampire", skill_type="Skill",
            skill_name="feed", unlocked_level=3, current_pct=0, adept_pct=95, category="survival",
        )
        self.db.update_character_vitals(char_name="Dracul", class_name="Vampire", level=10, resource_type="bp", resource_cur=30, resource_max=100)
        blood = BloodManager(self.db, gate, surv, clock=self.clock)
        self.assertEqual(blood.get_available_blood_skills(), {"initiate": None, "combat": None})

    def test_practice_zero_pct_verifies_real_pct_and_handles_no_points_and_missing_master(self) -> None:
        r_start = self.db.upsert_room(1716, "Temple Square", "Midgaard", visited=True)
        r_guild = self.db.upsert_room(
            1721,
            "Cleric Guild",
            "Midgaard",
            description="High Priestess waits here.",
            mobs_seen=["High Priestess"],
            visited=True,
        )
        self.db.upsert_room_exit(r_start, "north", to_room_key=r_guild, to_vnum=1721, verified=True)
        self.db.upsert_room_exit(r_guild, "south", to_room_key=r_start, to_vnum=1716, verified=True)

        self.db.upsert_help_topic("PRACTICE", 0, ["PRACTICE"], "PRACTICE", body_plain="Syntax: practice <skill>")
        self.db.upsert_help_topic("CLERIC", 0, ["CLERIC"], "CLERIC", body_plain="Cleric Guild")
        self.db.upsert_help_topic("CURE LIGHT", 1, ["CURE LIGHT"], "CURE LIGHT", body_plain="Cost: 10 mana.")

        self.db.upsert_skill("Cleric", "Spell", 1, "cure light", 95)
        self.db.upsert_skill("Cleric", "Spell", 3, "cause light", 95)
        self.db.upsert_character_skill(
            char_name="Loriska", class_name="Cleric", skill_type="Spell",
            skill_name="cure light", unlocked_level=1, current_pct=0, adept_pct=95, category="survival",
        )
        self.db.upsert_character_skill(
            char_name="Loriska", class_name="Cleric", skill_type="Spell",
            skill_name="cause light", unlocked_level=3, current_pct=20, adept_pct=95, category="combat",
        )
        self.db.update_character_vitals(
            char_name="Loriska",
            class_name="Cleric",
            level=3,
            hp_cur=40,
            hp_max=40,
            resource_type="m",
            resource_cur=100,
            resource_max=100,
            room_vnum=1716,
            room_key=r_start,
            practice_points=0,  # stale 0 before level-up!
        )

        # Case 1: Level-up clears stale practice_points=0 and trains 0% skill when MUD omits inline %
        state = {"pts": 1, "pcts": {"cure light": 0, "cause light": 20}, "master_present": True}

        async def transport(cmd: str) -> list[str]:
            if cmd == "north":
                self.db.update_character_vitals(room_vnum=1721, room_key=r_guild)
                return ["Cleric Guild", "High Priestess waits here.", "[Exits: south]"]
            if cmd == "south":
                self.db.update_character_vitals(room_vnum=1716, room_key=r_start)
                return ["Temple Square", "[Exits: north]"]
            if cmd == "practice":
                if not state["master_present"]:
                    return ["You have no practice points left." if state["pts"] == 0 else f"You have {state['pts']} practice points left."]
                return [
                    f"cure light           {state['pcts']['cure light']}%",
                    f"cause light          {state['pcts']['cause light']}%",
                    f"You have {state['pts']} practice points left.",
                ]
            if cmd == "practice cure light":
                if not state["master_present"]:
                    return ["There is no one here to practice with."]
                if state["pts"] <= 0:
                    return ["You don't have enough practice points."]
                state["pcts"]["cure light"] = 25
                state["pts"] -= 1
                return ["You practice cure light."]  # omits %, forcing verification query!
            if cmd == "practice cause light":
                if state["pts"] <= 0:
                    return ["You don't have enough practice points."]
                state["pcts"]["cause light"] = 45
                state["pts"] -= 1
                return [
                    "You practice cause light (45%).",
                    f"You have {state['pts']} practice points left.",
                ]
            return ["Ok."]

        gate = CommandGate(self.db, transport, clock=self.clock)
        surv = SurvivalPlanner(self.db, gate, clock=self.clock)
        mapper = WorldMapper(self.db, gate, mirror_to_mudlet=False, clock=self.clock)
        mgr = SkillsManager(self.db, gate, surv)

        # Level-up to level 4 resets stale practice_points=0 and trains 0% cure light -> 25% verified via follow-up practice
        res_lvl = asyncio.run(mgr.handle_game_lines_and_train(["You raise a level!! Welcome to level 4."], mapper=mapper))
        self.assertTrue(res_lvl["triggered"])
        self.assertEqual(res_lvl["trained"][0]["skill"], "cure light")
        self.assertEqual(res_lvl["trained"][0]["pct"], 25)
        self.assertTrue(res_lvl["trained"][0]["verified"])
        self.assertTrue(self.db.character_has_usable_skill("Cleric", "cure light", 4, char_name="Loriska"))
        rec_cl = self.db.get_character_skill_record("Loriska", "Cleric", "cure light")
        self.assertEqual(int(rec_cl["practice_verified"]), 1)
        self.assertEqual(int(self.db.get_character_state()["practice_points"]), 0)

        # Case 2: With 0 practice points, cause light stays untouched (no false failure) and training stops cleanly
        res_zero = asyncio.run(mgr.train_unlocked_skills(mapper=mapper))
        self.assertEqual(res_zero["reason"], "no_practice_points")
        rec_cause = self.db.get_character_skill_record("Loriska", "Cleric", "cause light")
        self.assertIsNone(rec_cause.get("practice_failed_reason"))

        # Case 3: Missing practice master in guild room defers unpractised skill cleanly without permanent failure
        self.db.update_character_vitals(practice_points=1)
        state["pts"] = 1
        state["master_present"] = False
        self.clock.advance(5.0)
        res_missing = asyncio.run(mgr.train_unlocked_skills(mapper=mapper))
        self.assertEqual(res_missing["reason"], "trainer_absent_in_room")
        rec_cause_after = self.db.get_character_skill_record("Loriska", "Cleric", "cause light")
        self.assertEqual(rec_cause_after["practice_failed_reason"], "trainer_absent_in_room")
        # Deferred skills temporarily excluded until backoff expires, never permanently marked unusable
        self.assertEqual(mgr.get_untrained_unlocked_skills(class_name="Cleric", level=4, char_name="Loriska"), [])
        self.assertTrue(self.db.character_has_usable_skill("Cleric", "cause light", 4, char_name="Loriska"))


if __name__ == "__main__":
    unittest.main()

