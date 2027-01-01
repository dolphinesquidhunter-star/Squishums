import asyncio
import tempfile
import unittest
from pathlib import Path
from typing import Any

from dod_bot_pkg.brain import BotBrain
from dod_bot_pkg.combat import CombatEngine
from dod_bot_pkg.command_gate import CommandGate
from dod_bot_pkg.config import BotConfig
from dod_bot_pkg.db import BotDatabase
from dod_bot_pkg.equipment import EquipmentManager
from dod_bot_pkg.ladder import AreaLadderManager, KnatSurveyManager
from dod_bot_pkg.mapper import WorldMapper
from dod_bot_pkg.orchestrator import BotOrchestrator
from dod_bot_pkg.planner import PlannedTask
from dod_bot_pkg.supplies import SuppliesManager, normalize_currency_to_copper
from dod_bot_pkg.survival import SurvivalPlanner


class FakeClock:
    def __init__(self, t: float = 10000.0) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t

    def advance(self, sec: float) -> None:
        self.t += sec


class TestGearSlotLifecycle(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = BotDatabase(Path(self.tmp.name) / "gear_upgrades.db")
        self.clock = FakeClock()
        self.room_key = self.db.upsert_room(1716, "Midgaard Square", "Midgaard", visited=True)
        self.db.update_character_vitals(
            char_name="Aldric",
            race="Human",
            class_name="Warrior",
            level=15,
            hp_cur=400,
            hp_max=400,
            resource_type="mana",
            resource_cur=150,
            resource_max=150,
            alignment=500,
            strength=15,
            room_vnum=1716,
            room_title="Midgaard Square",
            room_area="Midgaard",
            room_key=self.room_key,
        )

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def test_paired_slots_ears_and_ankle_parsing_equip_and_wishlist(self) -> None:
        gate = CommandGate(self.db, lambda c: asyncio.sleep(0, result=[]), clock=self.clock)
        surv = SurvivalPlanner(self.db, gate, clock=self.clock)
        eq = EquipmentManager(self.db, gate, surv, clock=self.clock)

        worn = eq.parse_equipment_output(
            [
                "You are using:",
                "<worn on ear>        a copper earring",
                "<worn on ear>        a bronze stud",
                "<worn around ankle>  a leather anklet",
                "<worn around ankle>  a silver ankle chain",
            ]
        )
        self.assertEqual(worn["ears"], "a copper earring")
        self.assertEqual(worn["ears_2"], "a bronze stud")
        self.assertEqual(worn["ankle"], "a leather anklet")
        self.assertEqual(worn["ankle_2"], "a silver ankle chain")

        # Now start fresh on ankle slots and test equipping slot 1, slot 2, then replacing weaker one
        self.db.remove_equipped_gear("ankle")
        self.db.remove_equipped_gear("ankle_2")
        self.db.remove_equipped_gear("ears")
        self.db.remove_equipped_gear("ears_2")

        ear1 = self.db.upsert_item(
            name="a ruby ear stud",
            keywords="ruby stud",
            item_type="armor",
            wear_location="ear",
            level=5,
            stats=[("Armor class", "4"), ("Affects hp", "10")],
        )
        ear2 = self.db.upsert_item(
            name="a sapphire earring",
            keywords="sapphire earring",
            item_type="armor",
            wear_location="ears",
            level=8,
            stats=[("Armor class", "8"), ("Affects hp", "20")],
        )
        ear3 = self.db.upsert_item(
            name="a diamond ear cuff",
            keywords="diamond cuff",
            item_type="armor",
            wear_location="ears",
            level=12,
            stats=[("Armor class", "14"), ("Affects damroll", "3"), ("Affects hp", "30")],
        )
        ank1 = self.db.upsert_item(
            name="a steel anklet",
            keywords="steel anklet",
            item_type="armor",
            wear_location="ankles",
            level=6,
            stats=[("Armor class", "6"), ("Affects dexterity", "1")],
        )

        sent: list[str] = []

        async def transport(cmd: str) -> list[str]:
            sent.append(cmd)
            if cmd.startswith("wear "):
                return [f"You wear {cmd[5:]}."]
            if cmd.startswith("remove "):
                return [f"You stop using {cmd[7:]}."]
            return ["Ok."]

        gate = CommandGate(self.db, transport, clock=self.clock)
        surv = SurvivalPlanner(self.db, gate, clock=self.clock)
        eq = EquipmentManager(self.db, gate, surv, clock=self.clock)

        r1 = asyncio.run(eq.equip_if_upgrade("stud", ear1))
        self.assertTrue(r1["equipped"])
        self.assertEqual(r1["slot"], "ears")

        r2 = asyncio.run(eq.equip_if_upgrade("earring", ear2))
        self.assertTrue(r2["equipped"])
        self.assertEqual(r2["slot"], "ears_2")

        # Replacing weaker paired slot (ears = ruby stud, weaker than sapphire earring)
        r3 = asyncio.run(eq.equip_if_upgrade("cuff", ear3))
        self.assertTrue(r3["equipped"])
        self.assertEqual(r3["slot"], "ears")
        self.assertEqual(r3["replaced"], "a ruby ear stud")
        self.assertIn("remove stud", sent)

        # Wishlist sees empty ankle / ankle_2 slot needs upgrade
        self.db.record_mob_drop("kobold", "a steel anklet")
        wish = eq.build_gear_wishlist()
        ankle_wishes = [w for w in wish if w["slot"] == "ankle"]
        self.assertEqual(len(ankle_wishes), 1)
        self.assertEqual(ankle_wishes[0]["item_name"], "a steel anklet")

        # best_known_loadout populates both ears and ears_2
        loadout = eq.best_known_loadout()
        self.assertEqual(loadout["ears"]["name"], "a diamond ear cuff")
        self.assertEqual(loadout["ears_2"]["name"], "a sapphire earring")
        self.assertEqual(loadout["ankle"]["name"], "a steel anklet")
        _ = ank1

    def test_dual_wield_and_two_handed_conflicts_and_rollback(self) -> None:
        self.db.upsert_skill("Warrior", "Skill", 10, "dual wield", 90)
        self.db.upsert_character_skill(
            char_name="Aldric", class_name="Warrior", skill_type="Skill",
            skill_name="dual wield", unlocked_level=10, current_pct=90, adept_pct=90, category="combat",
        )
        self.db.upsert_help_topic(
            primary_keyword="DUAL WIELD",
            min_level=10,
            aliases=["DUAL"],
            keywords_raw="DUAL WIELD",
            body_plain="Syntax: dual <weapon>\nWield a second weapon in your offhand.",
        )

        primary_k = self.db.upsert_item(
            name="a fine steel sword",
            keywords="steel sword",
            item_type="weapon",
            wear_location="wield",
            level=10,
            stats=[("Damage average", "14"), ("Affects damroll", "2")],
        )
        shield_k = self.db.upsert_item(
            name="an oak buckler",
            keywords="buckler",
            item_type="armor",
            wear_location="shield",
            level=5,
            stats=[("Armor class", "4")],
        )
        hold_k = self.db.upsert_item(
            name="a carved bone talisman",
            keywords="talisman",
            item_type="treasure",
            wear_location="hold",
            level=5,
            stats=[("Affects hp", "5")],
        )
        weak_off_k = self.db.upsert_item(
            name="a rusty dagger",
            keywords="dagger",
            item_type="weapon",
            wear_location="wield",
            level=1,
            stats=[("Damage average", "1")],
        )
        strong_off_k = self.db.upsert_item(
            name="a wicked obsidian dirk",
            keywords="dirk",
            item_type="weapon",
            wear_location="wield",
            level=12,
            stats=[("Damage average", "15"), ("Affects damroll", "4"), ("Affects hitroll", "3")],
        )
        claymore_2h_k = self.db.upsert_item(
            name="a massive two-handed claymore",
            keywords="claymore",
            item_type="weapon",
            wear_location="wield",
            special_properties="two-handed",
            level=15,
            stats=[("Damage average", "35"), ("Affects damroll", "8"), ("Affects hitroll", "5")],
        )

        sent: list[str] = []
        fail_claymore = True

        async def transport(cmd: str) -> list[str]:
            sent.append(cmd)
            if cmd == "wield claymore" and fail_claymore:
                return ["You try to heft a massive two-handed claymore, but fumble it."]
            if cmd.startswith("wield "):
                return [f"You wield {cmd[6:]}."]
            if cmd.startswith("dual "):
                return [f"You dual-wield {cmd[5:]}."]
            if cmd.startswith("wear "):
                return [f"You wear {cmd[5:]}."]
            if cmd.startswith("hold "):
                return [f"You hold {cmd[5:]}."]
            if cmd.startswith("remove "):
                return [f"You stop using {cmd[7:]}."]
            return []

        gate = CommandGate(self.db, transport, clock=self.clock)
        surv = SurvivalPlanner(self.db, gate, clock=self.clock)
        eq = EquipmentManager(self.db, gate, surv, clock=self.clock)

        self.db.upsert_equipped_gear(
            slot="wield",
            item_key=primary_k,
            item_name="a fine steel sword",
            keyword="sword",
            score=eq.score_item(primary_k).score,
        )
        self.db.upsert_equipped_gear(
            slot="shield",
            item_key=shield_k,
            item_name="an oak buckler",
            keyword="buckler",
            score=eq.score_item(shield_k).score,
        )
        self.db.upsert_equipped_gear(
            slot="hold",
            item_key=hold_k,
            item_name="a carved bone talisman",
            keyword="talisman",
            score=eq.score_item(hold_k).score,
        )

        # Weak offhand must NOT beat shield + hold combined score
        res_weak = asyncio.run(eq.equip_if_upgrade("dagger", weak_off_k, target_slot="dual_wield"))
        self.assertFalse(res_weak["equipped"])
        self.assertEqual(res_weak["reason"], "dual_wield_conflict_with_shield_or_hold")
        self.assertEqual(len(self.db.get_equipped_gear("shield")), 1)
        self.assertEqual(len(self.db.get_equipped_gear("hold")), 1)

        # Strong offhand DOES beat shield + hold -> removes both, uses `dual dirk`, deletes shield & hold rows
        res_strong = asyncio.run(eq.equip_if_upgrade("dirk", strong_off_k))
        self.assertTrue(res_strong["equipped"])
        self.assertEqual(res_strong["slot"], "dual_wield")
        self.assertIn("dual dirk", sent)
        self.assertIn("remove buckler", sent)
        self.assertIn("remove talisman", sent)
        self.assertEqual(set(res_strong["removed_conflicts"]), {"shield", "hold"})
        self.assertEqual(self.db.get_equipped_gear("shield"), [])
        self.assertEqual(self.db.get_equipped_gear("hold"), [])
        self.assertEqual(len(self.db.get_equipped_gear("dual_wield")), 1)

        # Trying to equip 2H claymore when it fails must roll back BOTH wield & dual_wield!
        res_2h_fail = asyncio.run(eq.equip_if_upgrade("claymore", claymore_2h_k))
        self.assertFalse(res_2h_fail["equipped"])
        self.assertIn("wield sword", sent)
        self.assertIn("dual dirk", sent)
        self.assertEqual(self.db.get_equipped_gear("wield")[0]["item_name"], "a fine steel sword")
        self.assertEqual(self.db.get_equipped_gear("dual_wield")[0]["item_name"], "a wicked obsidian dirk")

        # When 2H claymore succeeds, dual_wield conflict row is removed cleanly
        fail_claymore = False
        gate.clear_cooldown("equipment:wear:wield:claymore")
        self.clock.advance(40.0)
        res_2h_ok = asyncio.run(eq.equip_if_upgrade("claymore", claymore_2h_k))
        self.assertTrue(res_2h_ok["equipped"])
        self.assertEqual(self.db.get_equipped_gear("wield")[0]["item_name"], "a massive two-handed claymore")
        self.assertEqual(self.db.get_equipped_gear("dual_wield"), [])

    def test_too_heavy_preserves_old_weapon_and_does_not_mark_permanent_restriction(self) -> None:
        old_k = self.db.upsert_item(
            name="a bronze shortsword",
            keywords="shortsword",
            item_type="weapon",
            wear_location="wield",
            weight=5,
            level=3,
            stats=[("Damage average", "6")],
        )
        heavy_k = self.db.upsert_item(
            name="a colossal iron maul",
            keywords="maul",
            item_type="weapon",
            wear_location="wield",
            weight=35,
            level=10,
            stats=[("Damage average", "25"), ("Affects damroll", "5")],
        )
        sent: list[str] = []

        async def transport(cmd: str) -> list[str]:
            sent.append(cmd)
            if cmd == "remove shortsword":
                return ["You stop using a bronze shortsword."]
            if cmd == "wield maul":
                return ["It is too heavy for you to wield."]
            if cmd == "wield shortsword":
                return ["You wield a bronze shortsword."]
            return []

        gate = CommandGate(self.db, transport, clock=self.clock)
        surv = SurvivalPlanner(self.db, gate, clock=self.clock)
        eq = EquipmentManager(self.db, gate, surv, clock=self.clock)
        self.db.upsert_equipped_gear(
            slot="wield",
            item_key=old_k,
            item_name="a bronze shortsword",
            keyword="shortsword",
            score=15.0,
        )

        res = asyncio.run(eq.equip_if_upgrade("maul", heavy_k))
        self.assertFalse(res["equipped"])
        self.assertTrue(res["too_heavy"])
        self.assertFalse(res["restricted"])
        self.assertEqual(res["reason"], "too_heavy")
        self.assertIn("wield shortsword", sent)
        self.assertEqual(self.db.get_equipped_gear("wield")[0]["item_name"], "a bronze shortsword")
        self.assertFalse(self.db.is_item_restricted_for_class("a colossal iron maul", "Warrior"))
        heavy_row = self.db.get_item_with_stats(heavy_k)
        self.assertEqual(int(heavy_row["needs_review"]), 0)

    def test_durability_warnings_ignored_for_mob_condition_and_cleared_by_blacksmith(self) -> None:
        gate = CommandGate(self.db, lambda c: asyncio.sleep(0, result=[]), clock=self.clock)
        surv = SurvivalPlanner(self.db, gate, clock=self.clock)
        eq = EquipmentManager(self.db, gate, surv, clock=self.clock)
        combat = CombatEngine(self.db, gate, surv, equipment=eq)

        # Mob condition line must NEVER trigger repair_needed
        combat.feed_line("The goblin is in awful condition.")
        self.assertFalse(bool(self.db.get_kv("repair_needed")))

        # Combat gear damage warning DOES trigger repair_needed
        combat.feed_line("Your iron breastplate is badly damaged!")
        self.assertTrue(bool(self.db.get_kv("repair_needed")))

        # Reset and test equipment output detection
        self.db.set_kv("repair_needed", False)
        eq.parse_equipment_output(["<worn on body>  an iron breastplate [25%]"])
        self.assertTrue(bool(self.db.get_kv("repair_needed")))

        # Blacksmith visit clears repair_needed
        r_smith = self.db.upsert_room(12, "Knat Armory", "Knat", visited=True)
        self.db.upsert_room_exit(self.room_key, "east", to_room_key=r_smith, to_vnum=12, verified=True)
        self.db.upsert_knat_entity(
            entity_key="blacksmith::12",
            name="Borin",
            role="blacksmith",
            room_key=r_smith,
            room_vnum=12,
        )

        async def smith_transport(cmd: str) -> list[str]:
            if cmd == "east":
                self.db.update_character_vitals(room_vnum=12, room_key=r_smith, room_area="Knat")
                return ["Knat Armory", "Exits: west", "[400/400hp 150/150mana 100/100mv Room: <#12> ] >"]
            if cmd == "repair all":
                return ["Borin repairs all of your damaged equipment for 12 gold."]
            return ["Ok."]

        gate2 = CommandGate(self.db, smith_transport, clock=self.clock)
        mapper = WorldMapper(self.db, gate2)
        knat = KnatSurveyManager(self.db, gate2, equipment=eq, survival=surv, clock=self.clock)
        rep = asyncio.run(knat.visit_knat_service("blacksmith", mapper=mapper))
        self.assertTrue(rep["ok"])
        self.assertFalse(bool(self.db.get_kv("repair_needed")))

    def test_level_up_inspects_bags_and_equips_unlocked_upgrade_via_orchestrator(self) -> None:
        # Level 5 character carrying an Lv8 upgrade inside a leather backpack
        self.db.update_character_vitals(level=5, in_combat=0)
        starter_helm = self.db.upsert_item(
            name="a cracked leather cap",
            keywords="cap",
            item_type="armor",
            wear_location="head",
            level=1,
            stats=[("Armor class", "3")],
        )
        upgrade_helm = self.db.upsert_item(
            name="a gilded dragonhelm",
            keywords="dragonhelm",
            item_type="armor",
            wear_location="head",
            level=8,
            stats=[("Armor class", "20"), ("Affects hp", "30"), ("Affects damroll", "3")],
        )

        sent: list[str] = []
        in_bag = True

        async def transport(cmd: str) -> list[str]:
            nonlocal in_bag
            sent.append(cmd)
            if cmd == "inventory":
                if in_bag:
                    return ["You are carrying(1/20) items, Weight: 15 (max 150)", "  a sturdy leather backpack"]
                return [
                    "You are carrying(2/20) items, Weight: 22 (max 150)",
                    "  a sturdy leather backpack",
                    "  a gilded dragonhelm",
                ]
            if cmd == "look in backpack":
                return ["a sturdy leather backpack contains:", "  ( 1) a gilded dragonhelm"] if in_bag else ["Nothing."]
            if cmd == "get dragonhelm backpack":
                in_bag = False
                return ["You get a gilded dragonhelm from a sturdy leather backpack."]
            if cmd == "remove cap":
                return ["You stop using a cracked leather cap."]
            if cmd == "wear dragonhelm":
                return ["You wear a gilded dragonhelm."]
            return ["Ok."]

        gate = CommandGate(self.db, transport, clock=self.clock)
        surv = SurvivalPlanner(self.db, gate, clock=self.clock)
        eq = EquipmentManager(self.db, gate, surv, clock=self.clock)
        self.db.upsert_equipped_gear(
            slot="head",
            item_key=starter_helm,
            item_name="a cracked leather cap",
            keyword="cap",
            score=eq.score_item(starter_helm).score,
        )

        bag_snap = asyncio.run(eq.inspect_carried_bags())
        self.assertEqual(len(bag_snap["bags"]), 1)
        self.assertEqual(bag_snap["bag_contents"]["backpack"]["items"][0]["name"], "a gilded dragonhelm")

        # At level 5, upgrade_helm is too high level -> not in bag_upgrades
        self.db.set_kv("loadout_reeval_needed", True)
        re_lv5 = eq.reevaluate_loadout_if_needed()
        self.assertEqual(re_lv5["bag_upgrades"], [])

        # Level up to 8 -> parser/brain sets loadout_reeval_needed; orchestrator retrieves & equips!
        self.clock.advance(40.0)
        self.db.update_character_vitals(level=8)
        self.db.set_kv("loadout_reeval_needed", True)

        class _NoopPlanner:
            def plan_next_task(self, st: dict[str, Any]) -> PlannedTask:
                return PlannedTask(task_type="supplies_restock", category="supplies", reason="Post-level check")

        from dod_bot_pkg.catalogue import CatalogueManager
        from dod_bot_pkg.skills import SkillsManager

        cat = CatalogueManager(db=self.db, gate=gate, survival=surv, clock=self.clock)
        skills = SkillsManager(db=self.db, gate=gate, survival=surv)
        combat = CombatEngine(db=self.db, gate=gate, survival=surv, catalogue=cat, equipment=eq, clock=self.clock)
        mapper = WorldMapper(db=self.db, gate=gate, clock=self.clock)

        orch = BotOrchestrator(
            db=self.db,
            gate=gate,
            survival=surv,
            combat=combat,
            skills=skills,
            mapper=mapper,
            catalogue=cat,
            planner=_NoopPlanner(),
            equipment=eq,
            is_stopped=lambda: False,
            clock=self.clock,
        )
        orch.start()
        asyncio.run(orch.step_once())

        self.assertIn("get dragonhelm backpack", sent)
        self.assertIn("wear dragonhelm", sent)
        self.assertEqual(self.db.get_equipped_gear("head")[0]["item_name"], "a gilded dragonhelm")
        self.assertFalse(bool(self.db.get_kv("loadout_reeval_needed")))
        _ = upgrade_helm


class TestMultiCurrencyAndBank(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = BotDatabase(Path(self.tmp.name) / "bank.db")
        self.clock = FakeClock()
        self.r_shop = self.db.upsert_room(11, "Nestor's Shop", "Knat", visited=True)
        self.r_bank = self.db.upsert_room(13, "Bank of Knat", "Knat", visited=True)
        self.db.upsert_room_exit(self.r_shop, "south", to_room_key=self.r_bank, to_vnum=13, verified=True)
        self.db.upsert_room_exit(self.r_bank, "north", to_room_key=self.r_shop, to_vnum=11, verified=True)
        self.db.upsert_knat_entity(
            entity_key="bank::13",
            name="Knat Teller",
            role="bank",
            room_key=self.r_bank,
            room_vnum=13,
        )
        self.db.update_character_vitals(
            char_name="Kaelen",
            class_name="Warrior",
            level=10,
            hp_cur=200,
            hp_max=200,
            charisma=14,
            room_vnum=11,
            room_title="Nestor's Shop",
            room_area="Knat",
            room_key=self.r_shop,
        )

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def test_multi_currency_score_parsing_conversion_and_restock(self) -> None:
        self.assertEqual(normalize_currency_to_copper(2, "platinum"), 1000)
        self.assertEqual(normalize_currency_to_copper(5, "gold"), 500)
        self.assertEqual(normalize_currency_to_copper(3, "silver"), 30)
        self.assertEqual(normalize_currency_to_copper(9, "copper"), 9)

        gate = CommandGate(self.db, lambda c: asyncio.sleep(0, result=[]), clock=self.clock)
        sup = SuppliesManager(self.db, gate, auto_seed=False)
        parsed = sup.parse_score_stats(
            [
                "Score for Kaelen",
                "Platinum: 1   Gold: 2   Silver: 4   Copper: 5",
                "Intelligence: 12   Charisma: 14",
            ]
        )
        self.assertEqual(parsed["total_copper"], 745)
        self.assertEqual(parsed["gold"], 7)
        self.assertTrue(sup.can_afford(70, "silver"))  # 700c <= 745c
        self.assertTrue(sup.can_afford(1, "platinum"))
        self.assertFalse(sup.can_afford(2, "platinum"))

        # Test silver-priced healing scroll restock debits total_copper cleanly
        sk_n = self.db.upsert_shop("Nestor", self.r_shop, 11, "Knat", "list")
        self.db.upsert_shop_item(sk_n, "a scroll reading 'wehesl'", 50, "silver", 1, "inf", "[1 50 silver] wehesl")
        self.db.upsert_consumable(
            item_key="scroll_wehesl",
            item_name="a scroll reading 'wehesl'",
            keyword="wehesl",
            item_type="scroll",
            role="healing",
            effects=["heal"],
            count=0,
            identified=True,
            source_type="shop",
            source_name="Nestor",
            source_room_key=self.r_shop,
            price=50,
            needs_verification=False,
        )

        async def shop_transport(cmd: str) -> list[str]:
            if cmd == "buy wehesl":
                return ["You buy a scroll reading 'wehesl' for 50 silver."]
            return ["Ok."]

        gate2 = CommandGate(self.db, shop_transport, clock=self.clock)
        sup2 = SuppliesManager(self.db, gate2, auto_seed=False)
        plan = sup2.needs_restock()
        self.assertIsNotNone(plan)
        res = asyncio.run(sup2.restock_supplies())
        self.assertTrue(res["restocked"])
        self.assertEqual(self.db.get_character_state()["total_copper"], 245)  # 745 - 500 = 245

    def test_bank_help_balance_withdraw_and_shopping_auto_withdrawal(self) -> None:
        sk_n = self.db.upsert_shop("Nestor", self.r_shop, 11, "Knat", "list")
        self.db.upsert_shop_item(sk_n, "a scroll of wehesl", 15, "gold", 1, "unlimited", "15g wehesl", charisma_seen=14)
        self.db.upsert_shop_item(sk_n, "a grand steel breastplate", 180, "gold", 8, "1", "180g plate", charisma_seen=14)
        self.db.upsert_item(
            name="a grand steel breastplate",
            keywords="breastplate",
            item_type="armor",
            wear_location="body",
            level=8,
            value=180,
            stats=[("Armor class", "22"), ("Affects hp", "25")],
            source="shop:Nestor",
        )
        # Pre-stock 5 heal scrolls so shopping buys Priority 4 loadout breastplate
        self.db.upsert_consumable(
            item_key="scroll_wehesl",
            item_name="a scroll of wehesl",
            keyword="wehesl",
            item_type="scroll",
            role="healing",
            effects=["heal"],
            count=5,
            identified=True,
            needs_verification=False,
        )
        self.db.set_kv("book_of_the_lands_verified", True)
        self.db.set_kv("knat_food_stocked", True)
        self.db.set_kv("knat_water_stocked", True)

        # Character only carries 80 gold (8000c); floor = 50g -> short by 150g to buy 180g plate! Bank has 400 gold.
        self.db.update_character_vitals(gold=80, total_copper=8000)
        bank_copper = 40000
        sent: list[str] = []

        async def transport(cmd: str) -> list[str]:
            nonlocal bank_copper
            sent.append(cmd)
            if cmd == "south":
                self.db.update_character_vitals(room_vnum=13, room_key=self.r_bank)
                return ["Bank of Knat", "Exits: north", "[200/200hp 100/100mana 100/100mv Room: <#13> ] >"]
            if cmd == "north":
                self.db.update_character_vitals(room_vnum=11, room_key=self.r_shop)
                return ["Nestor's Shop", "Exits: south", "[200/200hp 100/100mana 100/100mv Room: <#11> ] >"]
            if cmd in ("help bank", "help withdraw", "help deposit", "help balance"):
                return ["BANK: Use balance, deposit <amount>, or withdraw <amount>."]
            if cmd == "balance":
                return [f"You have {bank_copper // 100} gold coins in the bank."]
            if cmd.startswith("withdraw "):
                amt = int(cmd.split()[1])
                bank_copper -= amt * 100
                return [f"You withdraw {amt} gold coins."]
            if cmd.startswith("deposit "):
                amt = int(cmd.split()[1])
                bank_copper += amt * 100
                return [f"You deposit {amt} gold coins."]
            if cmd == "buy breastplate":
                return ["You buy a grand steel breastplate."]
            if cmd == "wear breastplate":
                return ["You wear a grand steel breastplate."]
            return ["Ok."]

        gate = CommandGate(self.db, transport, clock=self.clock)
        surv = SurvivalPlanner(self.db, gate, clock=self.clock)
        sup = SuppliesManager(self.db, gate, auto_seed=False)
        eq = EquipmentManager(self.db, gate, surv, clock=self.clock)
        mapper = WorldMapper(self.db, gate)
        knat = KnatSurveyManager(
            self.db,
            gate,
            equipment=eq,
            supplies=sup,
            survival=surv,
            config=BotConfig(knat_gold_floor=50),
            clock=self.clock,
        )

        # First check bank balance via verified command
        bal = asyncio.run(knat.visit_knat_service("bank", mapper=mapper, action="balance"))
        self.assertTrue(bal["ok"])
        self.assertEqual(bal["bank_gold"], 400)
        self.assertIn("help bank", sent)
        self.assertIn("balance", sent)

        # Now run_knat_shopping automatically withdraws needed 150g from bank, travels back north, buys & wears breastplate!
        res = asyncio.run(knat.run_knat_shopping(mapper=mapper))
        self.assertGreaterEqual(res["bank_withdrawn_copper"], 15000)
        self.assertTrue(any(p["category"] == "loadout" and p["equipped"] for p in res["purchased"]))
        self.assertGreaterEqual(res["gold_after"], 50)
        self.assertIn("withdraw 150", sent)
        self.assertEqual(self.db.get_equipped_gear("body")[0]["item_name"], "a grand steel breastplate")

        # Deposit excess gold when carrying plenty
        self.db.update_character_vitals(gold=500, total_copper=50000)
        dep = asyncio.run(knat.visit_knat_service("bank", mapper=mapper, action="deposit", gold_floor=50))
        self.assertTrue(dep["ok"])
        self.assertEqual(dep["deposited"], 400)
        self.assertEqual(self.db.get_character_state()["gold"], 100)


class TestWaterFillAndRemoteResupply(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = BotDatabase(Path(self.tmp.name) / "resupply.db")
        self.clock = FakeClock()

        # Town graph: 10 (Square + Fountain) <-> 11 (Bakery) <-> 12 (Nestor Heals + Light) <-> 20 (Hunt Gate)
        # Disconnected remote room: 999 (Deep Cavern)
        self.r_sq = self.db.upsert_room(10, "Knat Square", "Knat", visited=True)
        self.db.conn.execute(
            "UPDATE rooms SET description = 'A fancy stone fountain spouts water here.', is_quest_hub = 1 WHERE room_key = ?",
            (self.r_sq,),
        )
        self.r_bakery = self.db.upsert_room(11, "Knat Bakery", "Knat", visited=True)
        self.r_shop = self.db.upsert_room(12, "Nestor Emporium", "Knat", visited=True)
        self.r_hunt = self.db.upsert_room(20, "Outskirts Trail", "Forest", visited=True)
        self.r_cavern = self.db.upsert_room(999, "Deep Cavern", "Abyss", visited=True)
        self.db.conn.commit()

        for a, d, b, bv in (
            (self.r_sq, "east", self.r_bakery, 11),
            (self.r_bakery, "west", self.r_sq, 10),
            (self.r_bakery, "east", self.r_shop, 12),
            (self.r_shop, "west", self.r_bakery, 11),
            (self.r_shop, "south", self.r_hunt, 20),
            (self.r_hunt, "north", self.r_shop, 12),
        ):
            self.db.upsert_room_exit(a, d, to_room_key=b, to_vnum=bv, verified=True)

        self.db.upsert_knat_entity(
            entity_key="fountain::10",
            name="Stone Fountain",
            role="fountain",
            room_key=self.r_sq,
            room_vnum=10,
        )
        sk_b = self.db.upsert_shop("Baker", self.r_bakery, 11, "Knat", "list")
        self.db.upsert_shop_item(sk_b, "a hearty meat pie", 5, "gold", 1, "unlimited", "5g pie")
        sk_n = self.db.upsert_shop("Nestor", self.r_shop, 12, "Knat", "list")
        self.db.upsert_shop_item(sk_n, "a scroll of wehesl", 15, "gold", 1, "unlimited", "15g wehesl")
        self.db.upsert_shop_item(sk_n, "an everburning torch", 10, "gold", 1, "unlimited", "10g torch")

        self.db.update_character_vitals(
            char_name="Aldric",
            class_name="Warrior",
            level=10,
            hp_cur=200,
            hp_max=200,
            gold=100,
            total_copper=10000,
            room_vnum=20,
            room_title="Outskirts Trail",
            room_area="Forest",
            room_key=self.r_hunt,
        )

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def test_satisfy_thirst_refills_carried_waterskin_after_help_fill(self) -> None:
        sent: list[str] = []

        async def transport(cmd: str) -> list[str]:
            sent.append(cmd)
            if cmd == "drink fountain":
                return ["You drink deeply from the fountain."]
            if cmd == "help fill":
                return ["Syntax: fill <container> <fountain>", "Fills a drink container."]
            if cmd == "fill waterskin fountain":
                return ["You fill a waterskin from the fountain."]
            return ["Ok."]

        gate = CommandGate(self.db, transport, clock=self.clock)
        surv = SurvivalPlanner(self.db, gate, clock=self.clock)
        res = asyncio.run(
            surv.satisfy_thirst(
                room_lines=["A fancy stone fountain spouts water here."],
                inventory_lines=["You are carrying:", "  an empty waterskin"],
            )
        )
        self.assertTrue(res.satisfied)
        self.assertEqual(res.filled_container, "waterskin")
        self.assertEqual(sent, ["drink fountain", "help fill", "fill waterskin fountain"])

    def test_remote_resupply_routes_food_water_heal_light_and_resumes_origin(self) -> None:
        sent: list[str] = []
        vnum_meta = {
            10: (self.r_sq, "Knat Square", "Knat", "Exits: east"),
            11: (self.r_bakery, "Knat Bakery", "Knat", "Exits: east west"),
            12: (self.r_shop, "Nestor Emporium", "Knat", "Exits: south west"),
            20: (self.r_hunt, "Outskirts Trail", "Forest", "Exits: north"),
        }
        adj = {
            (self.r_hunt, "north"): 12,
            (self.r_shop, "south"): 20,
            (self.r_shop, "west"): 11,
            (self.r_bakery, "east"): 12,
            (self.r_bakery, "west"): 10,
            (self.r_sq, "east"): 11,
        }

        async def transport(cmd: str) -> list[str]:
            sent.append(cmd)
            st = self.db.get_character_state()
            cur = st["room_key"]
            if (cur, cmd) in adj:
                nv = adj[(cur, cmd)]
                nk, rtitle, rarea, rexits = vnum_meta[nv]
                self.db.update_character_vitals(room_vnum=nv, room_title=rtitle, room_area=rarea, room_key=nk)
                return [rtitle, rexits, f"[200/200hp 100/100mv Room: <#{nv}> ] >"]
            if cmd == "inventory":
                return ["You are carrying:", "  a waterskin"]
            if cmd == "help fill":
                return ["Syntax: fill <container> <source>", "Fill a water container."]
            if cmd == "drink fountain":
                return ["You drink from the stone fountain."]
            if cmd == "fill waterskin fountain":
                return ["You fill a waterskin from the stone fountain."]
            if cmd.startswith("buy "):
                return [f"You buy {cmd[4:]}."]
            if cmd == "eat pie":
                return ["You eat a hearty meat pie."]
            if cmd == "hold torch":
                return ["You hold an everburning torch."]
            return ["Ok."]

        gate = CommandGate(self.db, transport, clock=self.clock)
        mapper = WorldMapper(self.db, gate)
        sup = SuppliesManager(self.db, gate, auto_seed=False)
        surv = SurvivalPlanner(self.db, gate, clock=self.clock, supplies=sup, mapper=mapper)

        res = asyncio.run(surv.resupply_remote_needs(["water", "food", "heal", "light"], return_to_origin=True))
        self.assertEqual(res["satisfied"], ["water", "food", "heal", "light"])
        self.assertEqual(res["failed"], {})
        self.assertTrue(res["resumed_origin"])
        self.assertEqual(self.db.get_character_state()["room_key"], self.r_hunt)
        self.assertEqual(res["filled_container"], "waterskin")
        self.assertEqual(self.db.get_equipped_gear("light")[0]["item_name"], "an everburning torch")
        # Spent 5g pie + 15g wehesl + 10g torch = 30g out of 100g -> 70g remaining
        self.assertEqual(self.db.get_character_state()["gold"], 70)

    def test_satisfy_thirst_remote_fallback_uses_recall_when_disconnected(self) -> None:
        self.db.update_character_vitals(room_vnum=999, room_title="Deep Cavern", room_area="Abyss", room_key=self.r_cavern)
        sent: list[str] = []

        async def transport(cmd: str) -> list[str]:
            sent.append(cmd)
            if cmd == "help recall":
                return ["Syntax: recall", "Returns you to Knat Square."]
            if cmd == "recall":
                self.db.update_character_vitals(room_vnum=10, room_area="Knat", room_key=self.r_sq)
                return ["You pray for transportation and appear in Knat Square."]
            if cmd == "inventory":
                return ["You are carrying:", "  nothing."]
            if cmd == "drink fountain":
                return ["You drink deeply from the stone fountain."]
            return ["Ok."]

        gate = CommandGate(self.db, transport, clock=self.clock)
        mapper = WorldMapper(self.db, gate)
        surv = SurvivalPlanner(self.db, gate, clock=self.clock, mapper=mapper)

        res = asyncio.run(surv.satisfy_thirst(room_lines=["Dark cavern walls."], inventory_lines=["You are carrying:", "  nothing."]))
        self.assertTrue(res.satisfied)
        self.assertEqual(res.source_used, "remote_fountain_via_recall")
        self.assertIn("recall", sent)
        self.assertIn("drink fountain", sent)
        self.assertEqual(self.db.get_character_state()["room_key"], self.r_sq)

    def test_unconfirmed_shop_purchases_never_debit_or_grant_items(self) -> None:
        self.db.update_character_vitals(
            room_vnum=12,
            room_title="Nestor Emporium",
            room_area="Knat",
            room_key=self.r_shop,
            gold=100,
            total_copper=10000,
        )
        self.db.upsert_consumable(
            item_key="scroll_wehesl",
            item_name="a scroll of wehesl",
            keyword="wehesl",
            item_type="scroll",
            role="healing",
            effects=["heal"],
            count=0,
            identified=True,
            source_type="shop",
            source_name="Nestor",
            source_room_key=self.r_shop,
            price=15,
            needs_verification=False,
        )

        async def deceptive_shop_transport(cmd: str) -> list[str]:
            if cmd.startswith("buy "):
                return ["You see no shopkeeper here to buy from."]
            return ["Ok."]

        gate = CommandGate(self.db, deceptive_shop_transport, clock=self.clock)
        mapper = WorldMapper(self.db, gate)
        sup = SuppliesManager(self.db, gate, auto_seed=False)
        surv = SurvivalPlanner(self.db, gate, clock=self.clock, supplies=sup, mapper=mapper)
        knat = KnatSurveyManager(self.db, gate, survival=surv, supplies=sup, clock=self.clock)

        # 1. supplies.restock_supplies must not debit currency or increment count
        rs = asyncio.run(sup.restock_supplies(mapper=mapper))
        self.assertFalse(rs["restocked"])
        self.assertEqual(self.db.get_character_state()["total_copper"], 10000)
        self.assertEqual(self.db.get_consumables(role="healing"), [])
        row_c = self.db.conn.execute("SELECT count FROM consumables WHERE item_key = 'scroll_wehesl'").fetchone()
        self.assertEqual(int(row_c["count"] or 0), 0)

        # 2. survival.resupply_remote_needs (`food`, `heal`, `light`) must not debit or credit phantom gear/consumables
        res_remote = asyncio.run(surv.resupply_remote_needs(["food", "heal", "light"], return_to_origin=False))
        self.assertEqual(res_remote["satisfied"], [])
        self.assertEqual(set(res_remote["failed"].keys()), {"food", "heal", "light"})
        self.assertEqual(self.db.get_character_state()["total_copper"], 10000)
        self.assertEqual(self.db.get_equipped_gear("light"), [])

        # 3. survival.satisfy_hunger local shop buy must not debit or learn food
        h_res = asyncio.run(surv.satisfy_hunger(room_lines=["Nestor Emporium"], allow_remote_resupply=False))
        self.assertFalse(h_res.satisfied)
        self.assertEqual(self.db.get_character_state()["total_copper"], 10000)

        # 4. ladder._attempt_shop_purchase must refuse unconfirmed reply without debiting funds
        lad_res = asyncio.run(
            knat._attempt_shop_purchase(
                item_name="an everburning torch",
                keyword="torch",
                price=10,
                currency="gold",
                category="light",
                shop_room_key=self.r_shop,
                gold_floor=20,
                max_refused=3,
                mapper=mapper,
            )
        )
        self.assertFalse(lad_res["bought"])
        self.assertEqual(self.db.get_character_state()["total_copper"], 10000)


if __name__ == "__main__":
    unittest.main()
