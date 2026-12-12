from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path

from dod_bot_pkg.catalogue import CatalogueManager, parse_identify_output
from dod_bot_pkg.combat import CombatEngine
from dod_bot_pkg.command_gate import CommandGate
from dod_bot_pkg.config import BotConfig
from dod_bot_pkg.db import BotDatabase
from dod_bot_pkg.equipment import EquipmentManager
from dod_bot_pkg.mapper import WorldMapper
from dod_bot_pkg.planner import TaskPlanner
from dod_bot_pkg.quests import QuestManager
from dod_bot_pkg.skills import SkillsManager
from dod_bot_pkg.survival import SurvivalPlanner


class FakeClock:
    def __init__(self, start: float = 500.0) -> None:
        self.t = start

    def __call__(self) -> float:
        return self.t

    def advance(self, dt: float) -> float:
        self.t += dt
        return self.t


class TestItemCatalogueAndCoverageFeatureSetB(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = str(Path(self._tmp.name) / "cat.db")
        self.report_path = str(Path(self._tmp.name) / "catalogue_report.txt")
        self.cfg = BotConfig(
            db_path=self.db_path,
            catalogue_report_path=self.report_path,
        )
        self.clock = FakeClock(500.0)
        self.db = BotDatabase(self.db_path)

        self.r_town = self.db.upsert_room(100, "Market Square", "Midgaard", visited=True)
        self.r_shop = self.db.upsert_room(101, "Armory", "Midgaard", visited=True)
        self.r_forest = self.db.upsert_room(200, "Quiet Woods", "Haon Dor", visited=True)
        self.r_cave = self.db.upsert_room(
            300, "Spider Den", "Danger Cave", visited=True
        )
        self.db.flag_room_aggro_on_entry(self.r_cave, "giant spider", mob_level=12)

        self.db.upsert_area(
            "Midgaard", "{ 1 10} Diku Midgaard", rec_min_level=1, rec_max_level=10, level_range="1-10"
        )
        self.db.upsert_area(
            "Haon Dor", "{ 2 10} Diku Haon Dor", rec_min_level=2, rec_max_level=10, level_range="2-10"
        )
        self.db.upsert_area(
            "Danger Cave", "{ 5 10} Builder Danger Cave", rec_min_level=5, rec_max_level=10, level_range="5-10"
        )

        self.db.upsert_room_exit(
            self.r_town, "east", to_room_key=self.r_shop, to_vnum=101, verified=True
        )
        self.db.upsert_room_exit(
            self.r_town, "west", to_room_key=self.r_forest, to_vnum=200, verified=True
        )

        self.db.update_character_vitals(
            char_name="Aria",
            class_name="Mage",
            race="Elf",
            level=6,
            alignment=450,
            hp_cur=100,
            hp_max=100,
            resource_type="mana",
            resource_cur=200,
            resource_max=200,
            room_vnum=100,
            room_title="Market Square",
            room_area="Midgaard",
            room_key=self.r_town,
            practice_points=0,
        )

    def tearDown(self) -> None:
        self.db.close()
        self._tmp.cleanup()

    def test_all_eight_item_sources_and_spells_line_logged(self) -> None:
        async def fake_transport(cmd: str) -> list[str]:
            if cmd == "list":
                return [
                    "[Lv Price] Item",
                    "[ 4   120] a sage wand",
                ]
            if cmd.startswith("look "):
                return [
                    "An elven guard stands here.",
                    "<wielded>           (Glowing) a silver longsword",
                    "<worn on body>      a gleaming breastplate",
                ]
            return []

        gate = CommandGate(self.db, fake_transport)
        surv = SurvivalPlanner(self.db, gate, clock=self.clock)
        cat = CatalogueManager(self.db, gate, surv, clock=self.clock, config=self.cfg)
        mapper = WorldMapper(
            self.db, gate, mirror_to_mudlet=False, clock=self.clock, catalogue=cat
        )
        quests = QuestManager(self.db, gate, surv, catalogue=cat)

        # 1. floor via mapper
        mapper._log_floor_items(["a dropped pebble"], self.r_town)
        # 2. shop:<keeper> via catalogue_shop
        asyncio.run(cat.catalogue_shop("Armorer", room_key=self.r_shop))
        # 3. container:<name>
        cat.log_item_encounter("a brass coin pouch", source="container:wooden box", origin_room_key=self.r_town)
        # 4. newbie chest
        cat.log_item_encounter("a leather belt", source="newbie chest", origin_room_key=self.r_town)
        # 5. corpse + 6. mob_drop
        cat.process_game_lines(
            [
                "goblin is DEAD!!",
                "You receive 120 experience points.",
                "The corpse of goblin holds: (Glowing) a goblin's dagger.",
            ],
            room_key=self.r_forest,
        )
        # 7. mob_equipment via look <mob>
        mob_eq = asyncio.run(cat.inspect_mob_equipment("guard", "elven guard", room_key=self.r_town))
        self.assertEqual(len(mob_eq), 2)
        # 8. quest_reward via QuestManager._complete_quest
        self.db.upsert_quest_record(
            "Aid the Mayor",
            "Speak to the mayor",
            status="in_progress",
            rewards_text="300 xp, a mayor's signet ring",
        )
        qrow = self.db.get_quest("Aid the Mayor")
        quests._complete_quest(qrow, rewards_text="300 xp, a mayor's signet ring")

        rows = self.db.conn.execute("SELECT name, source, seen_char_class, seen_char_level FROM items").fetchall()
        sources = {r["source"] for r in rows}
        self.assertIn("floor", sources)
        self.assertIn("shop:Armorer", sources)
        self.assertIn("container:wooden box", sources)
        self.assertIn("newbie chest", sources)
        self.assertIn("corpse", sources)
        self.assertIn("mob_equipment", sources)
        self.assertIn("quest_reward", sources)
        self.assertTrue(all(r["seen_char_class"] == "Mage" for r in rows))

        # Parse Level N spells of line in identify output
        parsed = parse_identify_output(
            [
                "Object 'wand sage' is type wand, extra flags magic.",
                "Weight is 2, value is 120, level is 4.",
                "Level 5 spells of: 'fireball' 'armor'.",
                "Affects intelligence by 2.",
            ]
        )
        self.assertEqual(parsed.spells_line, "Level 5 spells of: 'fireball' 'armor'.")

    def test_strict_safety_guards_and_needs_review_flagging(self) -> None:
        gate = CommandGate(self.db, lambda _c: asyncio.sleep(0, result=[]))
        surv = SurvivalPlanner(self.db, gate, clock=self.clock)
        cat = CatalogueManager(self.db, gate, surv, clock=self.clock, config=self.cfg)
        eq = EquipmentManager(self.db, gate, surv, cat)

        # Alignment rule for Mage/Elf: must stay >= 200
        self.db.conn.execute(
            "INSERT OR REPLACE INTO alignment_rules (scope_type, scope_name, min_align, max_align, source_help_topic, updated_at) VALUES ('class', 'Mage', 200, 1000, 'test', '2026-01-01T00:00:00Z')"
        )
        self.db.conn.commit()

        cursed_key = self.db.upsert_item(
            name="cursed crown",
            keywords="cursed crown",
            item_type="armor",
            wear_location="head",
            level=3,
            special_properties="cursed nodrop",
            stats=[("armor class", "10")],
        )
        locked_key = self.db.upsert_item(
            name="sealed gauntlets",
            keywords="sealed gauntlets",
            item_type="armor",
            wear_location="hands",
            level=3,
            special_properties="locked",
            stats=[("armor class", "10")],
        )
        shift_key = self.db.upsert_item(
            name="dark ring",
            keywords="dark ring",
            item_type="armor",
            wear_location="finger",
            level=3,
            special_properties="magic",
            stats=[("alignment", "-400"), ("mana", "25")],
        )

        ev_c = eq.score_item(cursed_key)
        ev_l = eq.score_item(locked_key)
        ev_s = eq.score_item(shift_key)
        self.assertFalse(ev_c.usable)
        self.assertIn("cursed", ev_c.refusal_reason or "")
        self.assertFalse(ev_l.usable)
        self.assertIn("locked", ev_l.refusal_reason or "")
        self.assertFalse(ev_s.usable)
        self.assertIn("alignment_shift", ev_s.refusal_reason or "")

        rev_names = {r["name"] for r in self.db.get_items_needing_review()}
        self.assertEqual(rev_names, {"cursed crown", "sealed gauntlets", "dark ring"})

    def test_best_known_loadout_and_keep_old_until_confirmed(self) -> None:
        async def fail_wear_transport(cmd: str) -> list[str]:
            if cmd.startswith("remove "):
                return ["You stop using robe."]
            if cmd == "wear robes":
                return ["You cannot wear that here!"]
            return ["Ok."]

        gate = CommandGate(self.db, fail_wear_transport)
        surv = SurvivalPlanner(self.db, gate, clock=self.clock)
        cat = CatalogueManager(self.db, gate, surv, clock=self.clock, config=self.cfg)
        eq = EquipmentManager(self.db, gate, surv, cat)

        k_low = self.db.upsert_item(
            name="apprentice robe",
            keywords="apprentice",
            item_type="armor",
            wear_location="body",
            level=2,
            stats=[("armor class", "5"), ("mana", "5")],
        )
        k_high_mage = self.db.upsert_item(
            name="archmage robes",
            keywords="robes",
            item_type="armor",
            wear_location="body",
            level=6,
            stats=[("intelligence", "4"), ("mana", "40")],
        )
        k_too_high_lvl = self.db.upsert_item(
            name="godly robes",
            keywords="godly",
            item_type="armor",
            wear_location="body",
            level=20,
            stats=[("intelligence", "10"), ("mana", "200")],
        )

        loadout = eq.best_known_loadout("Mage", 6, 450)
        self.assertIn("body", loadout)
        self.assertEqual(loadout["body"]["name"], "archmage robes")

        # Level-up sets loadout_reeval_needed flag & reevaluates automatically
        self.db.update_character_vitals(level=20)
        self.assertTrue(bool(self.db.get_kv("loadout_reeval_needed")))
        re_res = eq.reevaluate_loadout_if_needed()
        self.assertEqual(re_res["slots"]["body"]["name"], "godly robes")
        self.assertFalse(bool(self.db.get_kv("loadout_reeval_needed")))

        # Strictly keep old piece until new piece is confirmed worn
        self.db.upsert_equipped_gear(
            slot="body",
            item_key=k_low,
            item_name="apprentice robe",
            keyword="apprentice",
            score=10.0,
        )
        eq_res = asyncio.run(eq.equip_if_upgrade("robes", k_high_mage))
        self.assertFalse(eq_res["equipped"])
        self.assertEqual(eq_res["reason"], "new_item_not_confirmed_kept_old")
        # Equipped gear row remains apprentice robe
        self.assertEqual(self.db.get_equipped_gear("body")[0]["item_name"], "apprentice robe")

    def test_catalogue_coverage_learning_to_planning_and_safe_sweep(self) -> None:
        gate = CommandGate(self.db, lambda _c: asyncio.sleep(0, result=[]))
        surv = SurvivalPlanner(self.db, gate, clock=self.clock)
        skills = SkillsManager(self.db, gate, surv)
        cat = CatalogueManager(self.db, gate, surv, clock=self.clock, config=self.cfg)
        eq = EquipmentManager(self.db, gate, surv, cat)
        combat = CombatEngine(self.db, gate, surv, cat, clock=self.clock)
        planner = TaskPlanner(
            self.db, surv, combat, skills, eq, catalogue=cat, enforce_catalogue_phase=True
        )

        # Unlisted shop + not identify_capable -> stays "learning"
        self.db.upsert_shop("Bob", self.r_shop, 101, "Midgaard", raw_list_text="")
        self.assertEqual(cat.level_to_bracket(6), "1-10")
        self.assertEqual(cat.get_bracket_phase(6), "learning")

        # Add high-value gear upgrade -> STILL skipped during "learning" phase!
        self.db.upsert_item(
            name="scholar staff",
            keywords="scholar staff",
            item_type="weapon",
            wear_location="wield",
            level=4,
            stats=[("intelligence", "5"), ("mana", "50")],
            source="shop:Armorer",
        )
        self.assertEqual(eq.build_gear_wishlist(respect_phase=True), [])
        self.assertIsNone(eq.evaluate_gear_run(respect_phase=True))

        # Idle safe sweep avoids Danger Cave (dangerous/aggro_on_entry) and chooses lowest-coverage safe area
        self.db.record_kill("cityguard", self.r_town, 100, "Midgaard", xp_gained=100)
        plan_sweep = planner.plan_next_task(self.db.get_character_state())
        self.assertEqual(plan_sweep.task_type, "travel")
        self.assertEqual(plan_sweep.metadata.get("action"), "sweep_low_coverage")
        self.assertEqual(plan_sweep.target, "Haon Dor")

        # Meet ALL conditions for "planning" phase:
        # 1) identify_capable = True
        self.db.upsert_skill("Mage", "spell", 5, "identify", 80)
        self.db.upsert_character_skill(
            char_name="Aria", class_name="Mage", skill_type="spell",
            skill_name="identify", unlocked_level=5, current_pct=80, adept_pct=80, category="utility",
        )
        # 2) every known shop is listed
        self.db.upsert_shop("Bob", self.r_shop, 101, "Midgaard", raw_list_text="[1 10] dagger")
        # 3) >= 80% of known mobs in bracket killed >= 3 times
        self.db.upsert_mob("rabbit", mob_level=2)
        self.db.record_mob_spawn("rabbit", self.r_forest, 200, "Haon Dor")
        for _ in range(3):
            self.db.record_kill("rabbit", self.r_forest, 200, "Haon Dor", xp_gained=50)

        self.assertEqual(cat.get_bracket_phase(6), "planning")
        # Now gear_wishlist and gear_run become active!
        wishlist = eq.build_gear_wishlist(respect_phase=True)
        self.assertGreaterEqual(len(wishlist), 1)
        out_path = cat.write_catalogue_report()
        self.assertTrue(out_path.exists())
        report_txt = out_path.read_text(encoding="utf-8")
        self.assertIn("Current Phase: planning", report_txt)
        self.assertIn("[1-10]", report_txt)


if __name__ == "__main__":
    unittest.main()
