"""Offline replay & unit tests for Part 3 Gear and Knowledge Planner."""

from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path

from dod_bot_pkg.bosses import BossEngine
from dod_bot_pkg.catalogue import CatalogueManager
from dod_bot_pkg.combat import CombatEngine
from dod_bot_pkg.command_gate import CommandGate
from dod_bot_pkg.db import BotDatabase
from dod_bot_pkg.equipment import EquipmentManager
from dod_bot_pkg.learning import LearningEngine
from dod_bot_pkg.mapper import WorldMapper
from dod_bot_pkg.orchestrator import BotOrchestrator
from dod_bot_pkg.planner import TaskPlanner
from dod_bot_pkg.quests import QuestManager
from dod_bot_pkg.skills import SkillsManager
from dod_bot_pkg.survival import SurvivalPlanner


class FakeClock:
    def __init__(self, start: float = 2000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, sec: float) -> None:
        self.now += sec


class TestGearAndKnowledgePart3(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "test.db"
        self.db = BotDatabase(self.db_path)
        self.clock = FakeClock()

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def test_wishlist_built_from_items_drops_shops_quests_and_safe_loot_origin(self) -> None:
        r_town = self.db.upsert_room(100, "Market Square", "Midgaard", visited=True)
        r_cave = self.db.upsert_room(200, "Orc Den", "Orc Caves", visited=True)
        self.db.update_character_vitals(
            char_name="Kael",
            class_name="Warrior",
            level=20,
            hp_cur=250,
            hp_max=250,
            resource_type="m",
            resource_cur=100,
            resource_max=100,
            room_vnum=100,
            room_area="Midgaard",
            room_key=r_town,
            in_combat=0,
        )
        self.db.upsert_skill("Warrior", "Spell", 1, "identify", 95)
        self.db.upsert_character_skill(
            char_name="Kael", class_name="Warrior", skill_type="Spell",
            skill_name="identify", unlocked_level=1, current_pct=95, adept_pct=95, category="utility",
        )

        # Current weak weapon
        self.db.upsert_equipped_gear(
            slot="wield",
            item_key=None,
            item_name="rusty shortsword",
            keyword="shortsword",
            score=10.0,
        )

        # 1) Mob drop item with kill_history drop chance
        self.db.upsert_item(
            name="an obsidian longsword",
            keywords="obsidian longsword",
            item_type="weapon",
            wear_location="wield",
            level=15,
            weight=5,
            raw_identify_text="Object 'an obsidian longsword' is type weapon, extra flags none.\n",
            stats=[("Damage Average", "18"), ("Hitroll", "4"), ("Damroll", "5")],
        )
        self.db.record_mob_spawn("Orc Warlord", r_cave, 200, "Orc Caves")
        for _ in range(4):
            self.db.record_kill("Orc Warlord", r_cave, 200, "Orc Caves", xp_gained=300, time_to_kill_sec=6.0)
        self.db.record_mob_drop("Orc Warlord", "an obsidian longsword")

        # 2) Shop item for head slot
        self.db.upsert_item(
            name="a reinforced steel helm",
            keywords="steel helm",
            item_type="armor",
            wear_location="head",
            level=12,
            weight=4,
            raw_identify_text="Object 'a reinforced steel helm' is type armor.\n",
            stats=[("Armor Class", "15"), ("Constitution", "2")],
        )
        sk = self.db.upsert_shop("Armorer", r_town, 100, "Midgaard", "[12] 150 gold - a reinforced steel helm")
        self.db.upsert_shop_item(sk, "a reinforced steel helm", 150, "gold", 12, "unlimited", "steel helm")

        # 3) Quest reward from quest_catalog Equipment rating
        self.db.upsert_rating_scale(rating_word="Good", numeric_rank=4, category="Equipment")
        self.db.upsert_item(
            name="a cloak of the ancients",
            keywords="cloak ancients",
            item_type="armor",
            wear_location="about",
            level=18,
            weight=2,
            raw_identify_text="Object 'a cloak of the ancients' is type armor.\n",
            stats=[("Armor Class", "12"), ("Wisdom", "3"), ("HP", "20")],
        )
        self.db.upsert_quest_catalog_entry(
            title="Ancient Relics",
            keyword="RELICS",
            story_text="Recover the cloak of the ancients from the ruins.",
            suggested_level="18",
            difficulty="Moderate",
            quest_points_rating="Moderate",
            mobiles_rating="Moderate",
            puzzle_rating=None,
            puzzle_note=None,
            overall_rating="Good",
            equipment_rating="Good",
            equipment_note="Awards a cloak of the ancients",
            raw_text="Equipment : Good (Awards a cloak of the ancients)\n",
        )

        sent: list[str] = []

        async def transport(cmd: str) -> list[str]:
            sent.append(cmd)
            if cmd.startswith("get "):
                return ["You get a carved bone ring from the corpse of Orc Warlord."]
            if cmd.startswith("cast 'identify'"):
                return [
                    "Object 'a carved bone ring' is type armor, extra flags none.",
                    "Weight 1, value 120, level 14.",
                    "Wear locations: Finger.",
                    "Affects hitroll by 2.",
                    "Affects damroll by 3.",
                ]
            return []

        gate = CommandGate(self.db, transport, clock=self.clock)
        surv = SurvivalPlanner(self.db, gate, clock=self.clock)
        cat = CatalogueManager(self.db, gate, surv, clock=self.clock)
        equip = EquipmentManager(self.db, gate, surv, cat)

        wishlist = equip.build_gear_wishlist()
        names = [w["item_name"] for w in wishlist]
        self.assertIn("an obsidian longsword", names)
        self.assertIn("a reinforced steel helm", names)
        self.assertIn("a cloak of the ancients", names)

        sword_entry = next(w for w in wishlist if w["item_name"] == "an obsidian longsword")
        self.assertEqual(sword_entry["source_type"], "mob_drop")
        self.assertEqual(sword_entry["area"], "Orc Caves")
        self.assertAlmostEqual(sword_entry["drop_chance"], 0.25, places=3)
        self.assertGreater(sword_entry["upgrade_value"], 0)

        # Safe loot pickup & identify records origin_mob & origin_room_key
        loot_res = asyncio.run(
            equip.pickup_and_identify_loot(
                "a carved bone ring",
                mob_name="Orc Warlord",
                room_key=r_cave,
            )
        )
        self.assertTrue(loot_res["picked_up"])
        self.assertTrue(loot_res["identified"])
        self.assertEqual(loot_res["origin_mob"], "Orc Warlord")
        self.assertEqual(loot_res["origin_room_key"], r_cave)
        it = self.db.get_item_with_stats(loot_res["item_key"])
        self.assertEqual(it["origin_mob"], "Orc Warlord")
        self.assertEqual(it["origin_room_key"], r_cave)
        self.assertTrue(any(c.startswith("get ") for c in sent))
        self.assertTrue(any("cast 'identify'" in c for c in sent))

        # Unsafe (in_combat) blocks loot pickup
        self.db.update_character_vitals(in_combat=1)
        blocked = asyncio.run(equip.pickup_and_identify_loot("ring", mob_name="Orc", room_key=r_cave))
        self.assertFalse(blocked["picked_up"])
        self.assertEqual(blocked["reason"], "in_combat")

    def test_level_curve_prompt_xp_bottleneck_detection_and_planner_bypass(self) -> None:
        r_slow = self.db.upsert_room(10, "Dusty Path", "Slow Marsh", visited=True)
        r_fast = self.db.upsert_room(20, "Sunlit Glade", "Emerald Woods", visited=True)
        self.db.upsert_area("Slow Marsh", "10 - 20 Slow Marsh", rec_min_level=10, rec_max_level=20)
        self.db.upsert_area("Emerald Woods", "12 - 22 Emerald Woods", rec_min_level=12, rec_max_level=22)

        self.db.update_character_vitals(
            char_name="Kael",
            class_name="Warrior",
            level=15,
            hp_cur=250,
            hp_max=250,
            resource_type="m",
            resource_cur=100,
            resource_max=100,
            room_vnum=10,
            room_area="Slow Marsh",
            room_key=r_slow,
            in_combat=0,
        )

        async def transport(cmd: str) -> list[str]:
            return []

        gate = CommandGate(self.db, transport, clock=self.clock)
        surv = SurvivalPlanner(self.db, gate, clock=self.clock)
        skills = SkillsManager(self.db, gate, surv)
        cat = CatalogueManager(self.db, gate, surv, clock=self.clock)
        equip = EquipmentManager(self.db, gate, surv, cat)
        combat = CombatEngine(self.db, gate, surv, catalogue=cat, clock=self.clock)
        learning = LearningEngine(self.db, clock=self.clock)
        quests = QuestManager(self.db, gate, surv, learning=learning, quest_priority_min_level=80)

        # Prompt %X feeds level_xp_curve automatically via CombatEngine
        combat.replay_lines(["[BOT|250/250hp 100/100m 0/0bp 100/100mv 0 1500/12000 day Room:<#10>] >"])
        curve = {r["level"]: r for r in self.db.get_level_xp_curve()}
        self.assertIn(15, curve)
        self.assertEqual(curve[15]["xp_needed"], 12000)

        # Seed prior smooth levels + severe bottleneck at level 15
        learning.record_level_xp(12, 3000, observed_xp_per_hour=18000.0, area="Emerald Woods")
        learning.record_level_xp(13, 3500, observed_xp_per_hour=19000.0, area="Emerald Woods")
        learning.record_level_xp(14, 4000, observed_xp_per_hour=20000.0, area="Emerald Woods")
        learning.record_level_xp(15, 18000, observed_xp_per_hour=4500.0, area="Slow Marsh")

        # Seed kill_history showing Emerald Woods is much faster than Slow Marsh
        for _ in range(3):
            self.db.record_kill("Bog Toad", r_slow, 10, "Slow Marsh", xp_gained=50, time_to_kill_sec=20.0)
            self.db.record_kill("Forest Satyr", r_fast, 20, "Emerald Woods", xp_gained=450, time_to_kill_sec=6.0)

        analyzed = {r["level"]: r for r in learning.analyze_level_curve()}
        self.assertFalse(analyzed[13]["is_bottleneck"])
        self.assertTrue(analyzed[15]["is_bottleneck"])
        self.assertTrue(learning.is_bottleneck_level(15))

        zone_ttl = learning.estimate_time_to_level_by_zone(15, xp_needed=18000)
        self.assertGreaterEqual(len(zone_ttl), 2)
        self.assertEqual(zone_ttl[0]["area"], "Emerald Woods")
        self.assertLess(zone_ttl[0]["est_time_to_level_sec"], zone_ttl[1]["est_time_to_level_sec"])

        # Planner with an eligible quest bypasses min-level=80 gate during bottleneck level
        self.db.upsert_quest_record(
            name="Clear the Woods",
            raw_line="Slay Forest Satyr in Emerald Woods",
            status="pending",
            objective_type="kill_mob",
            target_mob="Forest Satyr",
            target_area="Emerald Woods",
            min_level=10,
        )
        planner = TaskPlanner(
            self.db,
            surv,
            combat,
            skills,
            equip,
            quests=quests,
            learning=learning,
            quest_priority_min_level=80,
        )
        plan_q = planner.plan_next_task(self.db.get_character_state())
        self.assertEqual(plan_q.task_type, "quest")
        self.assertTrue(plan_q.metadata.get("bottleneck_bypass"))

        # Without quests, bottleneck planner chooses fastest alternative zone
        self.db.update_quest_status("Clear the Woods", "completed")
        plan_zone = planner.plan_next_task(self.db.get_character_state())
        self.assertEqual(plan_zone.task_type, "travel")
        self.assertEqual(plan_zone.target, "Emerald Woods")
        self.assertTrue(plan_zone.metadata.get("bottleneck_bypass"))

    def test_gear_run_scheduled_only_when_risk_acceptable(self) -> None:
        r_town = self.db.upsert_room(100, "Market", "Midgaard", visited=True)
        r_shop = self.db.upsert_room(101, "Weapon Shop", "Midgaard", visited=True)
        r_lair = self.db.upsert_room(500, "Dragon Lair", "Dragon Spire", visited=True)
        self.db.upsert_room_exit(r_town, "east", r_shop, 101, verified=True)
        self.db.upsert_room_exit(r_shop, "west", r_town, 100, verified=True)

        self.db.update_character_vitals(
            char_name="Kael",
            class_name="Warrior",
            level=20,
            hp_cur=220,
            hp_max=220,
            resource_type="m",
            resource_cur=100,
            resource_max=100,
            room_vnum=100,
            room_area="Midgaard",
            room_key=r_town,
            in_combat=0,
        )
        self.db.upsert_equipped_gear(
            slot="wield",
            item_key=None,
            item_name="training blade",
            keyword="blade",
            score=5.0,
        )

        # Deadly unready boss dropping an enormous +80 upgrade
        self.db.upsert_mob(
            name="Ignis the Elder Dragon",
            consider_text="Ignis the Elder Dragon is a lot tougher than you (level 50).",
            mob_level=50,
        )
        self.db.upsert_mob_danger_stats(
            mob_name="Ignis the Elder Dragon",
            danger_score=10.0,
            max_burst=160,
            avg_dpr=80.0,
            deaths=1,
            is_boss=True,
        )
        self.db.record_mob_spawn("Ignis the Elder Dragon", r_lair, 500, "Dragon Spire")
        self.db.upsert_item(
            name="dragonfire claymore",
            keywords="claymore",
            item_type="weapon",
            wear_location="wield",
            level=45,
            weight=10,
            raw_identify_text="Object 'dragonfire claymore' is type weapon.\n",
            stats=[("Damage Average", "45"), ("Damroll", "10")],
        )
        self.db.record_mob_drop("Ignis the Elder Dragon", "dragonfire claymore")

        self.db.upsert_skill("Warrior", "Spell", 1, "identify", 95)
        self.db.upsert_character_skill(
            char_name="Kael",
            class_name="Warrior",
            skill_type="Spell",
            skill_name="identify",
            unlocked_level=1,
            current_pct=95,
            adept_pct=95,
            category="utility",
        )
        sent: list[str] = []

        async def transport(cmd: str) -> list[str]:
            sent.append(cmd)
            if cmd == "east":
                self.db.update_character_vitals(room_vnum=101, room_key=r_shop, room_title="Weapon Shop")
                return ["Weapon Shop", "[Exits: west]"]
            if cmd.startswith("buy "):
                return ["You buy a fine mithril longsword."]
            if cmd.startswith("cast 'identify'"):
                return [
                    "Object 'a fine mithril longsword' is type weapon.",
                    "Weight 4, value 500, level 18.",
                    "Wear locations: Wield.",
                    "Damage is 15 to 25 (average 20).",
                    "Affects hitroll by 5.",
                ]
            if cmd.startswith("remove ") or cmd.startswith("wield "):
                return ["Ok."]
            return []

        gate = CommandGate(self.db, transport, clock=self.clock)
        surv = SurvivalPlanner(self.db, gate, clock=self.clock)
        skills = SkillsManager(self.db, gate, surv)
        cat = CatalogueManager(self.db, gate, surv, clock=self.clock)
        equip = EquipmentManager(self.db, gate, surv, cat)
        bosses = BossEngine(self.db, gate, surv, skills=skills, clock=self.clock)
        combat = CombatEngine(self.db, gate, surv, catalogue=cat, bosses=bosses, clock=self.clock)
        mapper = WorldMapper(self.db, gate, bosses=bosses, clock=self.clock)
        planner = TaskPlanner(self.db, surv, combat, skills, equip, bosses=bosses)

        # Only deadly unready boss upgrade exists -> must NOT schedule gear_run
        task_blocked = planner.plan_next_task(self.db.get_character_state())
        self.assertNotEqual(task_blocked.task_type, "gear_run")

        # Now add a safe shop upgrade -> MUST schedule gear_run for the safe shop item
        self.db.upsert_item(
            name="a fine mithril longsword",
            keywords="mithril longsword",
            item_type="weapon",
            wear_location="wield",
            level=18,
            weight=4,
            raw_identify_text="Object 'a fine mithril longsword' is type weapon.\n",
            stats=[("Damage Average", "20"), ("Hitroll", "5")],
        )
        sk = self.db.upsert_shop("Master Smith", r_shop, 101, "Midgaard", "a fine mithril longsword")
        self.db.upsert_shop_item(sk, "a fine mithril longsword", 500, "gold", 18, "unlimited", "mithril longsword")

        task_safe = planner.plan_next_task(self.db.get_character_state())
        self.assertEqual(task_safe.task_type, "gear_run")
        self.assertEqual(task_safe.target, "a fine mithril longsword")
        self.assertEqual(task_safe.metadata.get("source_type"), "shop")

        # Execute gear_run via orchestrator
        orch = BotOrchestrator(
            db=self.db,
            gate=gate,
            survival=surv,
            combat=combat,
            skills=skills,
            equipment=equip,
            mapper=mapper,
            catalogue=cat,
            planner=planner,
            bosses=bosses,
            clock=self.clock,
        )
        orch.start("#botstart")
        res = asyncio.run(orch.step_once())
        self.assertTrue(res["executed"])
        self.assertEqual(res["task"], "gear_run")
        self.assertTrue(any(c.startswith("buy ") for c in sent))

    def test_knowledge_report_lists_all_required_sections(self) -> None:
        self.db.update_character_vitals(
            char_name="Kael",
            class_name="Warrior",
            level=25,
            hp_cur=280,
            hp_max=280,
            resource_type="m",
            resource_cur=90,
            resource_max=90,
        )
        self.db.upsert_equipped_gear(
            slot="finger",
            item_key=None,
            item_name="copper band",
            keyword="band",
            score=4.0,
        )
        self.db.upsert_item(
            name="ring of Titan Might",
            keywords="ring titan",
            item_type="armor",
            wear_location="finger",
            level=22,
            weight=1,
            raw_identify_text="Object 'ring of Titan Might' is type armor.\n",
            stats=[("Damroll", "8"), ("Hitroll", "6"), ("Strength", "3")],
        )
        sk = self.db.upsert_shop("Jeweler", "1::Shop::Midgaard", 1, "Midgaard", "ring of Titan Might")
        self.db.upsert_shop_item(sk, "ring of Titan Might", 800, "gold", 22, "1", "ring")

        self.db.upsert_mob(
            name="Lord Malakor",
            consider_text="Lord Malakor would kill you easily (level 60).",
            mob_level=60,
        )
        self.db.upsert_mob_danger_stats(
            mob_name="Lord Malakor",
            danger_score=11.5,
            max_burst=190,
            avg_dpr=95.0,
            deaths=2,
            flees=1,
            is_boss=True,
        )

        async def transport(cmd: str) -> list[str]:
            return []

        gate = CommandGate(self.db, transport, clock=self.clock)
        surv = SurvivalPlanner(self.db, gate, clock=self.clock)
        skills = SkillsManager(self.db, gate, surv)
        cat = CatalogueManager(self.db, gate, surv, clock=self.clock)
        equip = EquipmentManager(self.db, gate, surv, cat)
        bosses = BossEngine(self.db, gate, surv, skills=skills, clock=self.clock)
        report_file = Path(self.tmp.name) / "knowledge_report.txt"
        learning = LearningEngine(
            self.db,
            knowledge_report_path=report_file,
            equipment=equip,
            bosses=bosses,
            clock=self.clock,
        )

        learning.record_level_xp(23, 8000, observed_xp_per_hour=24000.0, area="Northern Plains")
        learning.record_level_xp(24, 9000, observed_xp_per_hour=25000.0, area="Northern Plains")
        learning.record_level_xp(25, 30000, observed_xp_per_hour=6000.0, area="Swamp")

        written = learning.write_knowledge_report()
        self.assertTrue(written.exists())
        text = written.read_text(encoding="utf-8")

        self.assertIn("=== Top 10 Wanted Upgrades ===", text)
        self.assertIn("ring of Titan Might", text)
        self.assertIn("=== Hardest Known Bosses & Readiness ===", text)
        self.assertIn("Lord Malakor", text)
        self.assertIn("NOT READY", text)
        self.assertIn("=== Bottleneck Levels ===", text)
        self.assertIn("Level 25", text)

    def test_corpse_loot_tries_get_kw_corpse_then_falls_back_to_get_kw(self) -> None:
        r_cave = self.db.upsert_room(200, "Goblin Lair", "Caves", visited=True)
        self.db.update_character_vitals(
            char_name="Kael",
            class_name="Mage",
            level=15,
            hp_cur=150,
            hp_max=150,
            room_vnum=200,
            room_key=r_cave,
            room_area="Caves",
            in_combat=0,
        )
        self.db.upsert_skill("Mage", "Spell", 5, "identify", 95)
        self.db.upsert_character_skill(
            char_name="Kael", class_name="Mage", skill_type="Spell",
            skill_name="identify", unlocked_level=5, current_pct=95, adept_pct=95, category="utility",
        )

        sent: list[str] = []

        async def transport(cmd: str) -> list[str]:
            sent.append(cmd)
            if cmd == "get dagger corpse":
                return ["That is not in the corpse."]
            if cmd == "get dagger":
                return ["You get an iron dagger."]
            if cmd.startswith("cast 'identify'"):
                return [
                    "Object 'an iron dagger' is type weapon, extra flags none.",
                    "Weight 2, value 45, level 5.",
                    "Wear locations: Wield.",
                    "Affects hitroll by 1.",
                ]
            return []

        gate = CommandGate(self.db, transport, clock=self.clock)
        surv = SurvivalPlanner(self.db, gate, clock=self.clock)
        cat = CatalogueManager(self.db, gate, surv, clock=self.clock)
        equip = EquipmentManager(self.db, gate, surv, cat)

        res = asyncio.run(
            equip.pickup_and_identify_loot(
                "an iron dagger",
                mob_name="Goblin",
                room_key=r_cave,
                already_in_inventory=False,
                from_corpse=True,
            )
        )
        self.assertTrue(res["picked_up"])
        self.assertTrue(res["identified"])
        self.assertIn("get dagger corpse", sent)
        self.assertIn("get dagger", sent)
        self.assertLess(sent.index("get dagger corpse"), sent.index("get dagger"))

    def test_gear_run_mob_drop_enforces_hunting_boss_and_combat_safety(self) -> None:
        from dod_bot_pkg.hunting import HuntingManager
        from dod_bot_pkg.mapper import WorldMapper
        from dod_bot_pkg.orchestrator import BotOrchestrator
        from dod_bot_pkg.planner import PlannedTask

        r_lair = self.db.upsert_room(300, "Crimson Lair", "Volcano", visited=True)
        self.db.upsert_room_exit(from_room_key=r_lair, direction="south", to_room_key=r_lair, to_vnum=300, verified=True)
        self.db.upsert_skill("Mage", "Skill", 1, "slash", 90)
        self.db.upsert_skill("Mage", "Spell", 5, "identify", 95)
        self.db.upsert_character_skill(
            char_name="Dorn", class_name="Mage", skill_type="Skill",
            skill_name="slash", unlocked_level=1, current_pct=90, adept_pct=90, category="combat",
        )
        self.db.upsert_character_skill(
            char_name="Dorn", class_name="Mage", skill_type="Spell",
            skill_name="identify", unlocked_level=5, current_pct=95, adept_pct=95, category="utility",
        )
        self.db.update_character_vitals(
            char_name="Dorn",
            class_name="Mage",
            level=12,
            hp_cur=140,
            hp_max=140,
            resource_type="mana",
            resource_cur=40,
            resource_max=40,
            room_vnum=300,
            room_key=r_lair,
            room_area="Volcano",
            in_combat=0,
        )
        self.db.set_kv("bootstrap_done", True)
        self.db.upsert_item(
            name="a volcano blade",
            keywords="volcano blade",
            item_type="weapon",
            wear_location="wield",
            level=10,
            weight=5,
            raw_identify_text="Object 'a volcano blade' is type weapon.\n",
            stats=[("Damage Average", "22"), ("Hitroll", "4")],
        )
        self.db.upsert_item(
            name="a steel mace",
            keywords="steel mace",
            item_type="weapon",
            wear_location="wield",
            level=10,
            weight=5,
            raw_identify_text="Object 'a steel mace' is type weapon.\n",
            stats=[("Damage Average", "14")],
        )

        sent: list[str] = []

        async def transport(cmd: str) -> list[str]:
            sent.append(cmd)
            if cmd in ("consider titan", "consider magma"):
                return ["The Magma Titan would kill you easily!"]
            if cmd == "consider kobold":
                return ["You could easily defeat a lava kobold."]
            if cmd in ("kill kobold", "slash kobold"):
                return [
                    "Your slash hits a lava kobold.",
                    "a lava kobold is DEAD!!",
                    "You receive 120 experience points.",
                    "[140/140hp 40/40m 100/100mv Room: <#300> ] >",
                ]
            if cmd == "get mace corpse":
                return ["You get a steel mace from corpse."]
            if cmd.startswith("cast 'identify'"):
                return [
                    "Object 'a steel mace' is type weapon, extra flags none.",
                    "Weight 5, value 100, level 10.",
                    "Wear locations: Wield.",
                    "Damage is 10 to 18 (average 14).",
                ]
            if cmd.startswith("wield "):
                return ["You wield a steel mace."]
            return []

        gate = CommandGate(self.db, transport, clock=self.clock)
        surv = SurvivalPlanner(self.db, gate, clock=self.clock)
        skills = SkillsManager(self.db, gate, surv)
        cat = CatalogueManager(self.db, gate, surv, clock=self.clock)
        equip = EquipmentManager(self.db, gate, surv, cat)
        bosses = BossEngine(self.db, gate, surv, skills=skills, clock=self.clock)
        combat = CombatEngine(self.db, gate, surv, cat, bosses=bosses, clock=self.clock)
        hunting = HuntingManager(self.db, gate, bosses=bosses, combat=combat, skills=skills)
        mapper = WorldMapper(self.db, gate, bosses=bosses, mirror_to_mudlet=False, clock=self.clock)

        target_plan = PlannedTask(
            task_type="gear_run",
            category="equipment",
            reason="Test unsafe mob drop",
            target="a volcano blade",
            metadata={"source_type": "mob_drop", "source_name": "The Magma Titan", "room_key": r_lair},
        )

        class _ForcedGearPlanner:
            def plan_next_task(self, _st):
                return target_plan

        orch = BotOrchestrator(
            db=self.db,
            gate=gate,
            survival=surv,
            combat=combat,
            skills=skills,
            equipment=equip,
            mapper=mapper,
            catalogue=cat,
            planner=_ForcedGearPlanner(),
            bosses=bosses,
            hunting=hunting,
            clock=self.clock,
        )
        orch.start("#botstart")

        # 1. Live consider shows far stronger -> must abort cleanly without sending kill
        res_bad = asyncio.run(orch.step_once())
        self.assertTrue(res_bad["executed"])
        self.assertFalse(res_bad["outcome"]["gear_run"])
        self.assertTrue(res_bad["outcome"]["blocked"])
        self.assertFalse(any(c.startswith("kill ") for c in sent))
        self.assertTrue(any(c.startswith("consider ") for c in sent))

        # 2. Safe mob_drop target -> considers via CommandGate, engages, loots, and equips
        sent.clear()
        self.db.upsert_room(300, "Crimson Lair", "Volcano", visited=True, mobs_seen=["a lava kobold"])
        target_plan = PlannedTask(
            task_type="gear_run",
            category="equipment",
            reason="Test safe mob drop",
            target="a steel mace",
            metadata={"source_type": "mob_drop", "source_name": "a lava kobold", "room_key": r_lair},
        )
        res_good = asyncio.run(orch.step_once())
        self.assertTrue(res_good["executed"])
        self.assertTrue(res_good["outcome"]["gear_run"])
        self.assertIn("consider kobold", sent)
        self.assertTrue(any(c in ("slash kobold", "kill kobold") for c in sent))
        self.assertTrue(res_good["outcome"]["loot"]["picked_up"])
        self.assertIn("wield mace", sent)


if __name__ == "__main__":
    unittest.main()
