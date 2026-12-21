import asyncio
import tempfile
import unittest
from pathlib import Path
from typing import Any

from dod_bot_pkg.brain import BotBrain
from dod_bot_pkg.catalogue import CatalogueManager
from dod_bot_pkg.combat import CombatActionSpec, CombatEngine
from dod_bot_pkg.command_gate import CommandGate
from dod_bot_pkg.config import BotConfig
from dod_bot_pkg.db import BotDatabase
from dod_bot_pkg.equipment import EquipmentManager
from dod_bot_pkg.mapper import WorldMapper
from dod_bot_pkg.orchestrator import BotOrchestrator
from dod_bot_pkg.planner import TaskPlanner
from dod_bot_pkg.run_analyzer import RunAnalyzer
from dod_bot_pkg.skills import SkillsManager
from dod_bot_pkg.survival import SurvivalPlanner


class FakeClock:
    def __init__(self, t: float = 3000.0) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t

    def advance(self, sec: float) -> None:
        self.t += sec


class TestClassCombatMastery(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = BotDatabase(Path(self.tmp.name) / "mastery.db")
        self.clock = FakeClock()

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def _seed_trainer_room(self, class_name: str) -> str:
        r_key = self.db.upsert_room(
            1801,
            f"The {class_name} Guild",
            "Midgaard",
            description=f"{class_name} Guildmaster waits here.",
            mobs_seen=[f"{class_name} Guildmaster"],
        )
        return r_key

    def test_help_train_and_class_priority_stat_training_all_archetypes(self) -> None:
        # Unverified help train must fail closed and trigger backoff
        r_mage = self._seed_trainer_room("Mage")
        self.db.update_character_vitals(
            char_name="Alden",
            class_name="Mage",
            level=5,
            train_points=4,
            room_vnum=1801,
            room_title="The Mage Guild",
            room_area="Midgaard",
            room_key=r_mage,
            intelligence=16,
            constitution=14,
            wisdom=12,
        )
        sent_no_help: list[str] = []

        async def transport_no_help(cmd: str) -> list[str]:
            sent_no_help.append(cmd)
            if cmd == "help train":
                return ["No help on that word."]
            return []

        gate0 = CommandGate(self.db, transport_no_help, clock=self.clock)
        surv0 = SurvivalPlanner(self.db, gate0, clock=self.clock)
        skills0 = SkillsManager(self.db, gate0, surv0)
        res_unverified = asyncio.run(skills0.train_stats_at_trainer())
        self.assertEqual(res_unverified["reason"], "help_train_unverified")
        self.assertFalse(any(c.startswith("train ") for c in sent_no_help))
        self.assertTrue(skills0.is_stat_training_backed_off())

        # Verify TaskPlanner skips train_stats while backed off, and schedules once backoff expires
        equip0 = EquipmentManager(self.db, gate0, surv0)
        combat0 = CombatEngine(self.db, gate0, surv0, clock=self.clock)
        planner0 = TaskPlanner(self.db, surv0, combat0, skills0, equip0)
        plan_backed_off = planner0.plan_next_task(self.db.get_character_state())
        self.assertNotEqual(plan_backed_off.target, "train_stats")
        self.clock.advance(125.0)
        self.assertFalse(skills0.is_stat_training_backed_off())
        plan_ready = planner0.plan_next_task(self.db.get_character_state())
        self.assertEqual(plan_ready.task_type, "training")
        self.assertEqual(plan_ready.target, "train_stats")

        # Now seed verified `help train` across archetypes with stat-maxing failover
        help_train_body = (
            "Syntax: train <str | int | wis | dex | con | hp | mana>\n"
            "Raise your primary attributes at your guildmaster."
        )
        self.db.upsert_help_topic(
            "TRAIN", 0, ["TRAIN"], "TRAIN", body_plain=help_train_body
        )

        archetypes = [
            ("Mage", {"int": 1, "con": 2, "wis": 2}, ["int", "con"]),
            ("Cleric", {"wis": 1, "con": 2, "int": 2}, ["wis", "con"]),
            ("Warrior", {"str": 1, "con": 2, "dex": 2}, ["str", "con"]),
            ("Thief", {"dex": 1, "str": 2, "con": 2}, ["dex", "str"]),
            ("Vampire", {"dex": 1, "str": 1, "con": 1, "hp": 2}, ["dex", "str", "con"]),
        ]
        for cls, caps, expected_seq in archetypes:
            db_cls = BotDatabase(Path(self.tmp.name) / f"train_{cls.lower()}.db")
            try:
                rk = db_cls.upsert_room(
                    1900,
                    f"The {cls} Guild",
                    "Midgaard",
                    mobs_seen=[f"{cls} Guildmaster"],
                )
                db_cls.upsert_help_topic(
                    "TRAIN", 0, ["TRAIN"], "TRAIN", body_plain=help_train_body
                )
                db_cls.upsert_help_topic(
                    "PRACTICE", 0, ["PRACTICE"], "PRACTICE", body_plain="Syntax: practice"
                )
                db_cls.upsert_help_topic(
                    cls.upper(), 0, [cls.upper()], cls.upper(), body_plain=f"The {cls} Guild."
                )
                db_cls.update_character_vitals(
                    char_name=f"Hero{cls}",
                    class_name=cls,
                    level=10,
                    train_points=len(expected_seq),
                    room_vnum=1900,
                    room_title=f"The {cls} Guild",
                    room_area="Midgaard",
                    room_key=rk,
                    strength=15,
                    intelligence=15,
                    wisdom=15,
                    dexterity=15,
                    constitution=15,
                )
                counts = dict(caps)
                trains_left = len(expected_seq)
                cmds: list[str] = []

                async def t_fn(cmd: str) -> list[str]:
                    nonlocal trains_left
                    cmds.append(cmd)
                    if cmd == "train":
                        return [f"You have {trains_left} training sessions left."]
                    if cmd.startswith("train "):
                        st_k = cmd.split()[1].strip().lower()
                        if trains_left <= 0:
                            return ["You don't have enough training sessions."]
                        if counts.get(st_k, 0) <= 0:
                            return [f"Your {st_k} is already at maximum."]
                        counts[st_k] -= 1
                        trains_left -= 1
                        return [
                            f"Your {st_k} increases!",
                            f"You have {trains_left} training sessions left.",
                        ]
                    return []

                gate = CommandGate(db_cls, t_fn, clock=self.clock)
                surv = SurvivalPlanner(db_cls, gate, clock=self.clock)
                skills = SkillsManager(db_cls, gate, surv)
                out = asyncio.run(skills.train_stats_at_trainer())
                self.assertEqual(out["reason"], "ok")
                trained_stats = [e["stat"] for e in out["trained"]]
                self.assertEqual(trained_stats, expected_seq)
                self.assertEqual(db_cls.get_character_state()["train_points"], 0)
            finally:
                db_cls.close()

    def test_trainer_practice_cap_75_vs_slist_adept_95_no_loop(self) -> None:
        r_mage = self._seed_trainer_room("Mage")
        self.db.upsert_help_topic("PRACTICE", 0, ["PRACTICE"], "PRACTICE", body_plain="Syntax: practice")
        self.db.upsert_help_topic("MAGE", 0, ["MAGE"], "MAGE", body_plain="The Mage Guild.")
        self.db.upsert_skill("Mage", "Spell", 5, "fireball", 95)
        self.db.update_character_vitals(
            char_name="Lyra",
            class_name="Mage",
            level=10,
            practice_points=5,
            room_vnum=1801,
            room_title="The Mage Guild",
            room_area="Midgaard",
            room_key=r_mage,
        )

        practice_calls = 0

        async def transport(cmd: str) -> list[str]:
            nonlocal practice_calls
            if cmd == "practice":
                return [
                    "fireball             75%",
                    "You have 5 practice sessions left.",
                ]
            if cmd == "practice fireball":
                practice_calls += 1
                return ["You cannot learn any more from a teacher."]
            return []

        gate = CommandGate(self.db, transport, clock=self.clock)
        surv = SurvivalPlanner(self.db, gate, clock=self.clock)
        skills = SkillsManager(self.db, gate, surv)

        res1 = asyncio.run(skills.train_unlocked_skills())
        self.assertEqual(res1["reason"], "ok")
        self.assertEqual(practice_calls, 1)

        c_skills = self.db.get_character_skills("Lyra", "Mage")
        self.assertEqual(len(c_skills), 1)
        self.assertEqual(c_skills[0]["trainer_capped"], 1)
        self.assertEqual(c_skills[0]["trainer_cap_pct"], 75)
        self.assertEqual(c_skills[0]["adept_pct"], 95)
        self.assertEqual(c_skills[0]["current_pct"], 75)

        # Must be excluded from untrained skills so bot does NOT loop
        self.assertEqual(skills.get_untrained_unlocked_skills(), [])
        res2 = asyncio.run(skills.train_unlocked_skills())
        self.assertEqual(res2["reason"], "all_adept")
        self.assertEqual(practice_calls, 1)

    def test_live_affects_sync_on_startup_reconnect_and_ooc(self) -> None:
        self.db.set_kv("active_buffs", ["armor", "bless"])
        self.db.set_kv("active_debuffs", ["curse"])
        affects_phase = 0

        async def transport(cmd: str) -> list[str]:
            if cmd == "affects":
                if affects_phase == 0:
                    return [
                        "You are affected by:",
                        "Spell: 'sanctuary' modifies armor class by -20 for 12 hours.",
                        "Spell: 'poison' modifies strength by -2 for 4 hours.",
                    ]
                return ["You have no affects."]
            return []

        gate = CommandGate(self.db, transport, clock=self.clock)
        surv = SurvivalPlanner(self.db, gate, clock=self.clock)
        combat = CombatEngine(self.db, gate, surv, clock=self.clock)

        r1 = asyncio.run(combat.sync_affects(force=True))
        self.assertTrue(r1["synced"])
        self.assertEqual(self.db.get_kv("active_buffs"), ["sanctuary"])
        self.assertEqual(self.db.get_kv("active_debuffs"), ["poison"])

        affects_phase = 1
        r2 = asyncio.run(combat.sync_affects(force=True))
        self.assertTrue(r2["synced"])
        self.assertTrue(r2["no_affects"])
        self.assertEqual(self.db.get_kv("active_buffs"), [])
        self.assertEqual(self.db.get_kv("active_debuffs"), [])

        # Test BotBrain._startup_sequence & _reconnect_and_sync_affects wiring
        async def run_brain_checks() -> None:
            cfg = BotConfig(
                db_path=str(Path(self.tmp.name) / "brain_affects.db"),
                profiles_path=str(Path(self.tmp.name) / "missing_profiles.json"),
                credentials_path=str(Path(self.tmp.name) / "missing_creds.json"),
                knowledge_report_path=str(Path(self.tmp.name) / "know.txt"),
                quest_report_path=str(Path(self.tmp.name) / "quest.txt"),
                catalogue_report_path=str(Path(self.tmp.name) / "cat.txt"),
                knat_report_path=str(Path(self.tmp.name) / "knat.txt"),
                blood_report_path=str(Path(self.tmp.name) / "blood.txt"),
                supplies_report_path=str(Path(self.tmp.name) / "sup.txt"),
                bootstrap_report_path=str(Path(self.tmp.name) / "boot.txt"),
                supervisor_report_path=str(Path(self.tmp.name) / "supervisor.txt"),
                fixes_report_path=str(Path(self.tmp.name) / "fixes.txt"),
            )
            brain = BotBrain(cfg, clock=self.clock)
            try:
                sync_calls: list[bool] = []

                async def fake_sync(force: bool = False) -> dict[str, Any]:
                    sync_calls.append(force)
                    return {"synced": True}

                async def fake_noop_async() -> None:
                    return None

                async def fake_ensure_login() -> bool:
                    return True

                brain.kill_switch_active = False
                brain.login.ensure_logged_in = fake_ensure_login  # type: ignore[method-assign]
                brain.prompt_manager.apply_verified_bot_config = fake_noop_async  # type: ignore[method-assign]
                brain.crawler.run_essential_crawl = fake_noop_async  # type: ignore[method-assign]
                brain.survival.learn_regen_rooms_from_help = lambda: None  # type: ignore[method-assign]
                brain.self_improver.recheck_blocked_goals = lambda: None  # type: ignore[method-assign]
                brain.combat.sync_affects = fake_sync  # type: ignore[method-assign]
                brain.orchestrator.run_loop = fake_noop_async  # type: ignore[method-assign]
                brain.orchestrator.start_background_tasks = lambda: None  # type: ignore[method-assign]
                brain.db.update_character_vitals(
                    char_name="Tester", class_name="Warrior", level=5, prompt_verified=1
                )

                await brain._startup_sequence()
                await brain._reconnect_and_sync_affects()
                self.assertEqual(sync_calls, [True, True])
            finally:
                brain.db.close()

        asyncio.run(run_brain_checks())

        # Test periodic OOC affects sync in BotOrchestrator.step_once()
        ooc_sync_count = 0

        class StubCombat(CombatEngine):
            async def sync_affects(self, *, force: bool = False) -> dict[str, Any]:
                nonlocal ooc_sync_count
                ooc_sync_count += 1
                return {"synced": True}

        stub_combat = StubCombat(self.db, gate, surv, clock=self.clock)
        skills = SkillsManager(self.db, gate, surv)
        equip = EquipmentManager(self.db, gate, surv)
        mapper = WorldMapper(self.db, gate, mirror_to_mudlet=False)
        planner = TaskPlanner(self.db, surv, stub_combat, skills, equip, mapper=mapper)
        cat = CatalogueManager(db=self.db, gate=gate, survival=surv, clock=self.clock)
        orch = BotOrchestrator(
            db=self.db,
            gate=gate,
            survival=surv,
            combat=stub_combat,
            skills=skills,
            equipment=equip,
            mapper=mapper,
            catalogue=cat,
            planner=planner,
            clock=self.clock,
        )
        orch.start("#botstart")
        self.db.update_character_vitals(
            char_name="Tester", class_name="Mage", level=10, hp_cur=100, hp_max=100, in_combat=0
        )
        self.clock.advance(orch.affects_sync_interval_sec + 5.0)
        asyncio.run(orch.step_once())
        self.assertGreaterEqual(ooc_sync_count, 1)

    def test_mob_immunity_detection_persistence_and_rotation_switch(self) -> None:
        self.db.update_character_vitals(
            char_name="Pyra",
            class_name="Mage",
            level=20,
            hp_cur=300,
            hp_max=300,
            resource_type="m",
            resource_cur=300,
            resource_max=300,
            in_combat=1,
        )
        self.db.upsert_skill("Mage", "Spell", 12, "fireball", 95)
        self.db.upsert_skill("Mage", "Spell", 18, "acid blast", 95)
        for sk_l, sk_n in ((12, "fireball"), (18, "acid blast")):
            self.db.upsert_character_skill(
                char_name="Pyra", class_name="Mage", skill_type="Spell",
                skill_name=sk_n, unlocked_level=sk_l, current_pct=95, adept_pct=95, category="combat",
            )
        self.db.upsert_help_topic(
            "FIREBALL", 12, ["FIREBALL"], "FIREBALL", body_plain="Cost: 15 mana. Deals fire damage."
        )
        self.db.upsert_help_topic(
            "ACID BLAST", 18, ["ACID BLAST"], "ACID BLAST", body_plain="Cost: 20 mana. Deals acid damage."
        )

        sent: list[str] = []

        async def transport(cmd: str) -> list[str]:
            sent.append(cmd)
            if "fireball" in cmd:
                return ["An iron golem is immune to fire."]
            if "acid blast" in cmd:
                return ["Your acid blast melts an iron golem!"]
            return ["Your strike hits an iron golem."]

        gate = CommandGate(self.db, transport, clock=self.clock)
        surv = SurvivalPlanner(self.db, gate, clock=self.clock)
        skills = SkillsManager(self.db, gate, surv)
        combat = CombatEngine(self.db, gate, surv, clock=self.clock)
        ra = RunAnalyzer(self.db, clock=self.clock)

        actions = [
            CombatActionSpec("cast 'fireball' {target}", "fireball", resource_cost=15, skill_name="fireball"),
            CombatActionSpec("cast 'acid blast' {target}", "acid_blast", resource_cost=20, skill_name="acid blast"),
            CombatActionSpec("kill {target}", "kill", resource_cost=0, requires_bp_safe=False, skill_name="kill"),
        ]
        combat.active_fight = combat._ensure_fight("an iron golem", "golem")

        r1 = asyncio.run(combat.run_combat_step("golem", actions))
        self.assertEqual(r1["action"], "cast 'fireball' golem")
        self.assertTrue(r1.get("immune_detected"))
        self.assertTrue(self.db.is_mob_immune_to("an iron golem", "fireball", help_body="Deals fire damage."))

        # Next combat step immediately switches away from fireball to acid blast
        r2 = asyncio.run(combat.run_combat_step("golem", actions))
        self.assertEqual(r2["action"], "cast 'acid blast' golem")

        # Also test unaffected / resists patterns
        combat.feed_line("an iron golem seems unaffected by your lightning bolt.")
        combat.feed_line("a stone dragon resists your chill touch.")
        self.assertTrue(self.db.is_mob_immune_to("an iron golem", "lightning bolt"))
        self.assertTrue(self.db.is_mob_immune_to("a stone dragon", "chill touch"))

        # Must survive transient log pruning
        self.db.log_raw_line("noise", "noise", False, "unknown")
        ra.prune_transient_logs()
        self.assertGreaterEqual(len(self.db.get_mob_immunities("an iron golem")), 2)

        # Rotation builder excludes immune spell for that mob
        plan = skills.build_combat_rotation(target_mob="an iron golem")
        self.assertIn("fireball", plan.excluded_for_immunity)
        self.assertFalse(any("fireball" in a.command_template for a in plan.combat_actions))
        self.assertTrue(any("acid blast" in a.command_template for a in plan.combat_actions))

    def test_openers_combat_skills_rescue_steal_and_concentration_pacing(self) -> None:
        # 1. Weapon-type detection & backstab/circle/tactical-help gating
        self.db.update_character_vitals(
            char_name="Shadow",
            class_name="Thief",
            level=25,
            hp_cur=400,
            hp_max=400,
            resource_type="m",
            resource_cur=200,
            resource_max=200,
            in_combat=0,
        )
        self.db.upsert_skill("Thief", "Skill", 1, "backstab", 95)
        self.db.upsert_skill("Thief", "Skill", 18, "circle", 95)
        self.db.upsert_skill("Thief", "Skill", 10, "gouge", 95)
        self.db.upsert_skill("Thief", "Skill", 8, "rescue", 95)
        self.db.upsert_skill("Thief", "Skill", 5, "steal", 95)
        self.db.upsert_skill("Thief", "Skill", 12, "trip", 95)  # NO help topic -> must stay excluded
        for sk_l, sk_n in (
            (1, "backstab"),
            (18, "circle"),
            (10, "gouge"),
            (8, "rescue"),
            (5, "steal"),
            (12, "trip"),
        ):
            self.db.upsert_character_skill(
                char_name="Shadow", class_name="Thief", skill_type="Skill",
                skill_name=sk_n, unlocked_level=sk_l, current_pct=95, adept_pct=95, category="combat",
            )

        self.db.upsert_help_topic("BACKSTAB", 1, ["BACKSTAB"], "BACKSTAB", body_plain="Syntax: backstab <target>. Requires piercing weapon out of combat.")
        self.db.upsert_help_topic("CIRCLE", 18, ["CIRCLE"], "CIRCLE", body_plain="Syntax: circle <target>. In combat only.")
        self.db.upsert_help_topic("GOUGE", 10, ["GOUGE"], "GOUGE", body_plain="Syntax: gouge <target>.")
        self.db.upsert_help_topic("RESCUE", 8, ["RESCUE"], "RESCUE", body_plain="Syntax: rescue <player>.")
        self.db.upsert_help_topic("STEAL", 5, ["STEAL"], "STEAL", body_plain="Syntax: steal <item> <target>.")

        # Equip piercing dagger vs slashing sword
        dagger_key = self.db.upsert_item(
            name="a sharp iron dagger",
            keywords="iron dagger",
            wear_location="wield",
            item_type="weapon",
            raw_identify_text="Damage is 5 to 12. Weapon type is pierce.",
        )
        self.db.upsert_equipped_gear(
            slot="wield",
            item_key=dagger_key,
            item_name="a sharp iron dagger",
            keyword="dagger",
            score=10.0,
        )

        conc_calls = 0
        lag_calls = 0
        sent_cmds: list[str] = []

        async def transport(cmd: str) -> list[str]:
            nonlocal conc_calls, lag_calls
            sent_cmds.append(cmd)
            if cmd == "backstab bandit":
                return ["You place a sharp iron dagger in the back of a bandit!"]
            if cmd == "circle bandit":
                return ["You circle behind a bandit and strike!"]
            if cmd == "rescue lyra":
                return ["You rescue Lyra from a bandit!"]
            if cmd == "steal coins merchant":
                return ["You stealthily pocket some coins from a merchant."]
            if cmd == "cast 'magic missile' rat":
                conc_calls += 1
                if conc_calls <= 5:
                    return ["You lost your concentration."]
                if lag_calls == 0:
                    lag_calls += 1
                    return ["You are off balance! Wait a moment."]
                return ["Your magic missile hits a bog rat!"]
            if cmd == "sac corpse":
                return ["The gods give you 15 copper coins for your sacrifice."]
            if cmd == "help sacrifice":
                return ["Syntax: sacrifice <object> or sac <object>."]
            return []

        gate = CommandGate(self.db, transport, clock=self.clock)
        surv = SurvivalPlanner(self.db, gate, clock=self.clock)
        skills = SkillsManager(self.db, gate, surv)
        equip = EquipmentManager(self.db, gate, surv)
        combat = CombatEngine(self.db, gate, surv, clock=self.clock, trusted_players={"Lyra"})

        self.assertEqual(equip.get_equipped_weapon_type(), "pierce")

        # Out-of-combat plan with pierce weapon includes backstab, excludes circle/trip/rescue/steal
        plan_ooc = skills.build_combat_rotation(in_combat=False, equipped_weapon_type="pierce")
        tmpls_ooc = [s.command_template for s in plan_ooc.combat_actions]
        self.assertIn("backstab {target}", tmpls_ooc)
        self.assertNotIn("circle {target}", tmpls_ooc)
        self.assertNotIn("trip {target}", tmpls_ooc)
        self.assertNotIn("rescue {target}", tmpls_ooc)
        self.assertNotIn("steal {target}", tmpls_ooc)

        # In-combat plan excludes backstab, includes circle
        plan_ic = skills.build_combat_rotation(in_combat=True, equipped_weapon_type="pierce")
        tmpls_ic = [s.command_template for s in plan_ic.combat_actions]
        self.assertNotIn("backstab {target}", tmpls_ic)
        self.assertIn("circle {target}", tmpls_ic)

        # Slash weapon must block backstab even out of combat
        sword_key = self.db.upsert_item(
            name="a steel broadsword",
            keywords="steel broadsword",
            wear_location="wield",
            item_type="weapon",
            raw_identify_text="Damage is 6 to 14. Weapon type is slash.",
        )
        self.db.upsert_equipped_gear(
            slot="wield",
            item_key=sword_key,
            item_name="a steel broadsword",
            keyword="broadsword",
            score=12.0,
        )
        self.assertEqual(equip.get_equipped_weapon_type(), "slash")
        plan_slash = skills.build_combat_rotation(in_combat=False, equipped_weapon_type="slash")
        self.assertFalse(any("backstab" in s.command_template for s in plan_slash.combat_actions))

        # Execution checks: backstab OOC w/ dagger succeeds, slash sword blocked at runtime
        r_bs = asyncio.run(
            combat.run_combat_step("bandit", plan_ooc.combat_actions, equipped_weapon_type="pierce")
        )
        self.assertEqual(r_bs["action"], "backstab bandit")

        combat.active_fight = None
        self.db.update_character_vitals(in_combat=0)
        r_bs_slash = asyncio.run(
            combat.run_combat_step("bandit", plan_ooc.combat_actions, equipped_weapon_type="slash")
        )
        self.assertNotEqual(r_bs_slash.get("action"), "backstab bandit")

        # Rescue trusted ally in need; refuse mob or untrusted player
        self.db.update_character_vitals(in_combat=1)
        combat.active_fight = combat._ensure_fight("a bandit", "bandit")
        res_untrusted = asyncio.run(combat.try_rescue_trusted_ally(ally_name="Stranger"))
        self.assertFalse(res_untrusted["rescued"])
        res_mob = asyncio.run(combat.try_rescue_trusted_ally(ally_name="bandit"))
        self.assertFalse(res_mob["rescued"])
        res_trusted = asyncio.run(
            combat.try_rescue_trusted_ally(recent_lines=["a bandit hits Lyra hard!"])
        )
        self.assertTrue(res_trusted["rescued"])
        self.assertEqual(res_trusted["command"], "rescue lyra")

        # Steal out-of-combat safe vs blocked in-combat / player / alignment unsafe
        res_steal_ic = asyncio.run(combat.try_steal_from_mob("merchant", mob_name="a merchant"))
        self.assertFalse(res_steal_ic["stolen"])
        combat.active_fight = None
        self.db.update_character_vitals(in_combat=0)
        res_steal_player = asyncio.run(combat.try_steal_from_mob("bob", is_player=True))
        self.assertFalse(res_steal_player["stolen"])
        res_steal_ok = asyncio.run(combat.try_steal_from_mob("merchant", mob_name="a merchant"))
        self.assertTrue(res_steal_ok["stolen"])
        self.assertEqual(res_steal_ok["command"], "steal coins merchant")

        # 5 consecutive "You lost your concentration." + combat lag must NOT trigger 3-repeat lockout or failure cooldown!
        mm_actions = [CombatActionSpec("cast 'magic missile' {target}", "magic_missile", resource_cost=5, skill_name="magic missile")]
        self.db.update_character_vitals(in_combat=1)
        combat.active_fight = combat._ensure_fight("a bog rat", "rat")
        for _ in range(5):
            rc = asyncio.run(combat.run_combat_step("rat", mm_actions))
            self.assertEqual(rc["outcome"], "concentration_lost")
            self.assertTrue(rc["concentration_lost"])
        self.assertFalse(gate.is_on_cooldown("combat:action:magic_missile"))
        self.assertEqual(gate.failure_count_for("combat:action:magic_missile"), 0)

        # Lag response triggers wait state pacing without failure cooldown
        rlag = asyncio.run(combat.run_combat_step("rat", mm_actions))
        self.assertEqual(rlag["outcome"], "combat_lag")
        self.assertTrue(rlag["lag_detected"])
        rwait = asyncio.run(combat.run_combat_step("rat", mm_actions))
        self.assertEqual(rwait["outcome"], "waiting_combat_lag")
        self.clock.advance(1.5)
        rok = asyncio.run(combat.run_combat_step("rat", mm_actions))
        self.assertEqual(rok["outcome"], "ok")

        # Post-kill corpse sacrifice checks
        combat.active_fight = None
        self.db.update_character_vitals(in_combat=0, total_copper=10)
        sac_own = asyncio.run(equip.verify_and_sacrifice_corpse(mob_name="Shadow"))
        self.assertFalse(sac_own["sacrificed"])
        sac_unlooted = asyncio.run(equip.verify_and_sacrifice_corpse(mob_name="a bandit", has_unlooted_items=True))
        self.assertFalse(sac_unlooted["sacrificed"])
        self.db.upsert_quest_record(
            "Bandit Trophy",
            "Bring me the bandit head from a bandit.",
            target_mob="a bandit",
            target_item="bandit head",
            status="in_progress",
        )
        sac_quest = asyncio.run(equip.verify_and_sacrifice_corpse(mob_name="a bandit"))
        self.assertFalse(sac_quest["sacrificed"])
        sac_ok = asyncio.run(equip.verify_and_sacrifice_corpse(mob_name="a bog rat"))
        self.assertTrue(sac_ok["sacrificed"])
        self.assertEqual(sac_ok["copper_gained"], 15)
        self.assertEqual(self.db.get_character_state()["total_copper"], 25)


if __name__ == "__main__":
    unittest.main()
