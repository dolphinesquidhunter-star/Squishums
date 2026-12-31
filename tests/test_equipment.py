import asyncio
import tempfile
import unittest
from pathlib import Path

from dod_bot_pkg.catalogue import CatalogueManager
from dod_bot_pkg.command_gate import CommandGate
from dod_bot_pkg.db import BotDatabase
from dod_bot_pkg.equipment import EquipmentManager
from dod_bot_pkg.survival import SurvivalPlanner
from dod_bot_pkg.supplies import SuppliesManager, execute_buy_exact


class FakeClock:
    def __init__(self, t: float = 3000.0) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t

    def advance(self, sec: float) -> None:
        self.t += sec


class TestEquipmentManager(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = BotDatabase(Path(self.tmp.name) / "equip.db")
        self.clock = FakeClock()
        self.room_key = self.db.upsert_room(1716, "Midgaard Armory", "Midgaard")
        self.db.update_character_vitals(
            char_name="Aldric",
            race="Human",
            class_name="Warrior",
            level=20,
            hp_cur=500,
            hp_max=500,
            resource_type="m",
            resource_cur=150,
            resource_max=150,
            alignment=500,
            room_vnum=1716,
            room_title="Midgaard Armory",
            room_area="Midgaard",
            room_key=self.room_key,
        )

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def test_scores_two_items_picks_better_and_states_why(self) -> None:
        gate = CommandGate(self.db, lambda c: asyncio.sleep(0, result=[]), clock=self.clock)
        surv = SurvivalPlanner(self.db, gate, clock=self.clock)
        eq = EquipmentManager(self.db, gate, surv)

        iron_key = self.db.upsert_item(
            name="an iron breastplate",
            keywords="iron breastplate",
            item_type="armor",
            wear_location="body",
            special_properties="magic",
            weight=12,
            value=200,
            level=10,
            stats=[
                ("Armor class", "10"),
                ("Affects hp", "10"),
            ],
        )
        dragon_key = self.db.upsert_item(
            name="a dragonscale breastplate",
            keywords="dragonscale breastplate",
            item_type="armor",
            wear_location="body",
            special_properties="glow magic",
            weight=10,
            value=3000,
            level=18,
            stats=[
                ("Armor class", "25"),
                ("Affects hitroll", "3"),
                ("Affects damroll", "4"),
                ("Affects strength", "2"),
                ("Affects hp", "30"),
            ],
        )

        cmp_res = eq.compare_items(iron_key, dragon_key)
        self.assertIsNotNone(cmp_res["winner"])
        self.assertEqual(cmp_res["winner"].name, "a dragonscale breastplate")
        self.assertIn("a dragonscale breastplate", cmp_res["explanation"])
        self.assertIn("damroll", cmp_res["explanation"])
        self.assertIn("ac", cmp_res["explanation"])

    def test_refuses_restricted_item_by_alignment_class_and_level(self) -> None:
        gate = CommandGate(self.db, lambda c: asyncio.sleep(0, result=[]), clock=self.clock)
        surv = SurvivalPlanner(self.db, gate, clock=self.clock)
        eq = EquipmentManager(self.db, gate, surv)

        # 1. anti-good on a good character (align = +500)
        anti_good_key = self.db.upsert_item(
            name="an unholy obsidian ring",
            keywords="obsidian ring",
            item_type="armor",
            wear_location="finger",
            special_properties="anti-good magic",
            weight=1,
            value=1500,
            level=10,
            stats=[("Affects damroll", "5"), ("Affects hitroll", "5")],
        )
        ev1 = eq.score_item(anti_good_key)
        self.assertFalse(ev1.usable)
        self.assertIn("anti-good", ev1.refusal_reason or "")
        res1 = asyncio.run(eq.equip_if_upgrade("ring", anti_good_key))
        self.assertFalse(res1["equipped"])

        # 2. anti-warrior / mage-only class restriction
        mage_staff_key = self.db.upsert_item(
            name="a robe of high sorcery",
            keywords="sorcery robe",
            item_type="armor",
            wear_location="body",
            special_properties="anti-warrior mage-only",
            weight=3,
            value=2000,
            level=15,
            stats=[("Affects intelligence", "4")],
        )
        ev2 = eq.score_item(mage_staff_key)
        self.assertFalse(ev2.usable)
        self.assertIn("class_restricted", ev2.refusal_reason or "")

        # 3. Item level above character level (25 > 20)
        high_lvl_key = self.db.upsert_item(
            name="a titan warhammer",
            keywords="warhammer",
            item_type="weapon",
            wear_location="wield",
            special_properties="glow",
            weight=15,
            value=5000,
            level=25,
            stats=[("Damage average", "35")],
        )
        ev3 = eq.score_item(high_lvl_key)
        self.assertFalse(ev3.usable)
        self.assertIn("level_restricted", ev3.refusal_reason or "")

    def test_auto_equip_keeps_old_piece_until_new_confirmed_worn(self) -> None:
        old_key = self.db.upsert_item(
            name="a bronze longsword",
            keywords="bronze longsword",
            item_type="weapon",
            wear_location="wield",
            weight=8,
            value=100,
            level=5,
            stats=[("Damage average", "8")],
        )
        new_key = self.db.upsert_item(
            name="a runed steel greatsword",
            keywords="greatsword",
            item_type="weapon",
            wear_location="wield",
            weight=10,
            value=900,
            level=18,
            stats=[("Damage average", "16"), ("Affects damroll", "3")],
        )

        self.db.upsert_equipped_gear(
            slot="wield",
            item_key=old_key,
            item_name="a bronze longsword",
            keyword="longsword",
            score=28.0,
        )

        fail_new = True
        sent: list[str] = []

        async def transport(cmd: str) -> list[str]:
            sent.append(cmd)
            if cmd == "remove longsword":
                return ["You stop using a bronze longsword."]
            if cmd == "wield greatsword":
                if fail_new:
                    return ["You can't wield that right now."]
                return ["You wield a runed steel greatsword."]
            if cmd == "wield longsword":
                return ["You wield a bronze longsword."]
            return []

        gate = CommandGate(self.db, transport, clock=self.clock)
        surv = SurvivalPlanner(self.db, gate, clock=self.clock)
        eq = EquipmentManager(self.db, gate, surv)

        # Case 1: New item fails to equip -> old piece MUST be re-wielded and preserved in equipped_gear!
        res_fail = asyncio.run(eq.equip_if_upgrade("greatsword", new_key))
        self.assertFalse(res_fail["equipped"])
        self.assertIn("wield longsword", sent)
        cur = self.db.get_equipped_gear("wield")[0]
        self.assertEqual(cur["item_name"], "a bronze longsword")

        # Case 2: New item confirms worn -> equipped_gear updated
        fail_new = False
        gate.clear_cooldown("equipment:wear:wield:greatsword")
        self.clock.advance(40.0)
        res_ok = asyncio.run(eq.equip_if_upgrade("greatsword", new_key))
        self.assertTrue(res_ok["equipped"])
        cur2 = self.db.get_equipped_gear("wield")[0]
        self.assertEqual(cur2["item_name"], "a runed steel greatsword")

    def test_carry_limit_20_weight_limit_and_want_list(self) -> None:
        # Seed shop with a backpack and a strong shield
        shop_key = self.db.upsert_shop("Armorer", self.room_key, 1716, "Midgaard", "shop list")
        self.db.upsert_shop_item(shop_key, "a sturdy leather backpack", 50, "gold", 1, "inf", "[1 50 gold] a sturdy leather backpack")
        shield_key = self.db.upsert_item(
            name="a radiant tower shield",
            keywords="tower shield",
            item_type="armor",
            wear_location="shield",
            weight=9,
            value=1200,
            level=18,
            stats=[("Armor class", "20"), ("Affects hp", "25")],
        )
        self.db.upsert_shop_item(shop_key, "a radiant tower shield", 1200, "gold", 18, "1", "[18 1200 gold] a radiant tower shield")
        self.db.record_mob_drop("elder dragon", "a dragonscale helm")
        self.db.upsert_item(
            name="a dragonscale helm",
            keywords="dragonscale helm",
            item_type="armor",
            wear_location="head",
            weight=5,
            value=3000,
            level=19,
            stats=[("Armor class", "22"), ("Affects damroll", "5"), ("Affects hp", "40")],
        )

        # Spare gear in DB so manager puts spare gear into bag and sells junk
        self.db.upsert_item(
            name="an iron buckler",
            keywords="buckler",
            item_type="armor",
            wear_location="shield",
            weight=6,
            value=120,
            level=8,
            stats=[("Armor class", "8")],
        )

        sent: list[str] = []

        async def transport(cmd: str) -> list[str]:
            sent.append(cmd)
            if cmd.startswith("buy "):
                return ["You buy a sturdy leather backpack for 50 gold."]
            if cmd.startswith("put "):
                return ["You put it in a sturdy leather backpack."]
            if cmd.startswith("sell "):
                return ["You sell it for 15 gold."]
            return []

        gate = CommandGate(self.db, transport, clock=self.clock)
        surv = SurvivalPlanner(self.db, gate, clock=self.clock)
        eq = EquipmentManager(self.db, gate, surv)

        inv_lines = [
            "You are carrying(20/20) items, Weight: 195 (max 200)",
            "a slice of wayfarer's bread",
            "an iron buckler",
            "a rusty tin cup",
            "a torn goblin rag",
            "a chipped wooden club",
        ]
        snap = eq.parse_inventory_output(inv_lines)
        self.assertEqual(snap.carrying_count, 20)
        self.assertEqual(snap.carrying_max, 20)
        self.assertEqual(snap.weight_cur, 195)
        self.assertEqual(snap.weight_max, 200)
        self.assertFalse(eq.can_carry_more())

        res = asyncio.run(eq.manage_carry_and_weight(inventory_lines=inv_lines))
        self.assertTrue(res["action_taken"])
        self.assertEqual(res["bought_bag"], "a sturdy leather backpack")
        self.assertIn("an iron buckler", res["stowed"])
        self.assertTrue(len(res["sold"]) >= 1)
        self.assertLess(res["carrying_after"], 20)
        self.assertEqual(self.db.get_character_state()["inventory_count"], res["carrying_after"])
        self.assertTrue(eq.can_carry_more())

        want_list = eq.refresh_want_list()
        self.assertEqual(len(want_list), 2)
        self.assertEqual(want_list[0]["item_name"], "a dragonscale helm")
        self.assertEqual(want_list[0]["source_type"], "mob_drop")
        self.assertEqual(want_list[1]["item_name"], "a radiant tower shield")
        self.assertEqual(want_list[1]["source_type"], "shop")

    def test_best_loadout_does_not_assume_catalogued_items_are_in_empty_inventory(self) -> None:
        item_key = self.db.upsert_item(
            name="a level-gated silver breastplate",
            keywords="silver breastplate",
            item_type="armor",
            wear_location="body",
            weight=8,
            value=500,
            level=20,
            stats=[("Armor class", "18"), ("Affects hp", "20")],
        )
        self.assertTrue(item_key)

        sent: list[str] = []

        async def transport(cmd: str) -> list[str]:
            sent.append(cmd)
            # A successful inventory query with no carried items.
            if cmd == "inventory":
                return ["You are carrying(0/20) items, Weight: 0 (max 200)"]
            return []

        gate = CommandGate(self.db, transport, clock=self.clock)
        surv = SurvivalPlanner(self.db, gate, clock=self.clock)
        eq = EquipmentManager(self.db, gate, surv)

        result = asyncio.run(eq.apply_best_known_loadout())

        self.assertEqual(result["equipped"], [])
        self.assertTrue(any(s.get("name") == "a level-gated silver breastplate" for s in result["skipped"]))
        self.assertEqual(sent, ["inventory"])

    def test_loot_pickup_requires_positive_server_confirmation(self) -> None:
        sent: list[str] = []

        async def transport(cmd: str) -> list[str]:
            sent.append(cmd)
            if cmd == "get sword":
                return ["Ok."]
            return []

        gate = CommandGate(self.db, transport, clock=self.clock)
        surv = SurvivalPlanner(self.db, gate, clock=self.clock)
        eq = EquipmentManager(self.db, gate, surv)

        result = asyncio.run(eq.pickup_and_identify_loot("a battered sword", mob_name="goblin"))

        self.assertFalse(result["picked_up"])
        self.assertFalse(result["identified"])
        self.assertEqual(result["reason"], "get_failed")
        self.assertEqual(sent, ["get sword"])
        self.assertEqual(
            self.db.conn.execute("SELECT COUNT(*) FROM mob_drops").fetchone()[0],
            0,
        )

    def test_corpse_loot_generic_acknowledgement_falls_back_without_false_pickup(self) -> None:
        sent: list[str] = []

        async def transport(cmd: str) -> list[str]:
            sent.append(cmd)
            if cmd == "get sword corpse":
                return ["Ok."]
            if cmd == "get sword":
                return ["You don't see that here."]
            return []

        gate = CommandGate(self.db, transport, clock=self.clock)
        surv = SurvivalPlanner(self.db, gate, clock=self.clock)
        eq = EquipmentManager(self.db, gate, surv)

        result = asyncio.run(
            eq.pickup_and_identify_loot(
                "a battered sword",
                mob_name="goblin",
                from_corpse=True,
            )
        )

        self.assertFalse(result["picked_up"])
        self.assertEqual(result["reason"], "get_failed")
        self.assertEqual(sent, ["get sword corpse", "get sword"])
        self.assertEqual(
            self.db.conn.execute("SELECT COUNT(*) FROM mob_drops").fetchone()[0],
            0,
        )

    def test_loot_pickup_accepts_explicit_get_confirmation(self) -> None:
        sent: list[str] = []

        async def transport(cmd: str) -> list[str]:
            sent.append(cmd)
            if cmd == "get sword":
                return ["You get a battered sword."]
            if cmd.startswith("examine ") or cmd.startswith("identify "):
                return ["You see nothing special."]
            return []

        gate = CommandGate(self.db, transport, clock=self.clock)
        surv = SurvivalPlanner(self.db, gate, clock=self.clock)
        eq = EquipmentManager(self.db, gate, surv)

        result = asyncio.run(eq.pickup_and_identify_loot("a battered sword", mob_name="goblin"))

        self.assertTrue(result["picked_up"])
        self.assertEqual(sent[0], "get sword")
        self.assertEqual(
            self.db.conn.execute("SELECT COUNT(*) FROM mob_drops").fetchone()[0],
            1,
        )

    def test_individual_repair_requires_positive_confirmation(self) -> None:
        self.db.set_kv(
            "damaged_worn_items",
            [{
                "slot": "wield",
                "base_slot": "wield",
                "item_name": "a battered sword",
                "keyword": "sword",
                "condition": "damaged",
                "severe": False,
            }],
        )
        self.db.set_kv("worn_item_copies", {"a battered sword": 1})
        self.db.set_kv("repair_needed", True)

        sent: list[str] = []

        async def transport(cmd: str) -> list[str]:
            sent.append(cmd)
            if cmd == "remove sword":
                return ["You stop using a battered sword."]
            if cmd == "repair sword":
                return ["Ok."]
            if cmd == "wield sword":
                return ["You wield a battered sword."]
            return []

        gate = CommandGate(self.db, transport, clock=self.clock)
        surv = SurvivalPlanner(self.db, gate, clock=self.clock)
        eq = EquipmentManager(self.db, gate, surv)

        result = asyncio.run(eq.repair_damaged_gear(room_key=self.room_key))

        self.assertFalse(result["ok"])
        self.assertEqual(result["mended"], 0)
        self.assertEqual(len(result["still_damaged"]), 1)
        self.assertTrue(self.db.get_kv("repair_needed"))
        self.assertEqual(sent, ["remove sword", "repair sword", "wield sword"])

    def test_electrum_shop_price_uses_fifty_copper_in_gear_reachability(self) -> None:
        self.db.update_character_vitals(total_copper=49, gold=0)
        shop_key = self.db.upsert_shop("Electrum Armorer", self.room_key, 1716, "Midgaard", "shop list")
        item_key = self.db.upsert_item(
            name="a fine electrum breastplate",
            keywords="electrum breastplate",
            item_type="armor",
            wear_location="body",
            weight=8,
            value=900,
            level=18,
            stats=[
                ("Armor class", "20"),
                ("Affects hp", "20"),
                ("Affects hitroll", "2"),
                ("Affects damroll", "3"),
                ("Affects strength", "2"),
                ("Affects constitution", "2"),
                ("Affects dexterity", "1"),
                ("Affects saves", "-2"),
                ("Affects mana", "10"),
                ("Affects move", "10"),
            ],
        )
        self.assertTrue(item_key)
        self.db.upsert_shop_item(shop_key, "a fine electrum breastplate", 1, "electrum", 18, "1", "[18 1 electrum] a fine electrum breastplate")

        gate = CommandGate(self.db, lambda c: asyncio.sleep(0, result=[]), clock=self.clock)
        surv = SurvivalPlanner(self.db, gate, clock=self.clock)
        eq = EquipmentManager(self.db, gate, surv)

        wishlist = eq.build_gear_wishlist()
        shop_candidate = next(w for w in wishlist if w["item_name"] == "a fine electrum breastplate")
        self.assertEqual(shop_candidate["shop_key"], shop_key)
        self.assertIsNone(eq.find_reachable_gear_upgrade(min_upgrade_value=1.0))
        regear_short = eq.plan_lost_corpse_regear()
        self.assertFalse(any(step.get("source") == "shop" for step in regear_short["steps"]))
        self.db.update_character_vitals(total_copper=50, gold=0)
        regear_affordable = eq.plan_lost_corpse_regear()
        self.assertTrue(any(step.get("source") == "shop" and step.get("cost_copper") == 50 for step in regear_affordable["steps"]))
        candidate = eq.find_reachable_gear_upgrade(min_upgrade_value=1.0)
        self.assertIsNotNone(candidate)
        self.assertEqual(candidate["currency"], "electrum")
        self.assertEqual(candidate["price"], 1)

    def test_two_handed_weapon_is_not_removed_for_shield_only_loadout(self) -> None:
        sword_key = self.db.upsert_item(
            name="a great two-handed sword",
            keywords="great sword",
            item_type="weapon",
            wear_location="wield",
            weight=15,
            value=1000,
            level=18,
            special_properties="two-handed",
            stats=[("Damage average", "30")],
        )
        shield_key = self.db.upsert_item(
            name="a radiant tower shield",
            keywords="tower shield",
            item_type="armor",
            wear_location="shield",
            weight=9,
            value=1200,
            level=18,
            stats=[("Armor class", "20"), ("Affects hp", "25")],
        )
        self.db.upsert_equipped_gear(
            slot="wield",
            item_key=sword_key,
            item_name="a great two-handed sword",
            keyword="great sword",
            score=50.0,
        )

        sent: list[str] = []

        async def transport(cmd: str) -> list[str]:
            sent.append(cmd)
            return []

        gate = CommandGate(self.db, transport, clock=self.clock)
        surv = SurvivalPlanner(self.db, gate, clock=self.clock)
        eq = EquipmentManager(self.db, gate, surv)
        eq._is_equipped_slot_two_handed = lambda gear: True
        eq.best_known_loadout = lambda **kwargs: {
            "shield": {
                "name": "a radiant tower shield",
                "keyword": "tower shield",
                "item_key": shield_key,
                "score": 80.0,
            }
        }

        async def fake_equip(keyword: str, item_key: str, **kwargs) -> dict:
            return {"equipped": True, "slot": "shield"}

        eq.equip_if_upgrade = fake_equip
        result = asyncio.run(
            eq.apply_best_known_loadout(
                available_item_names={"a radiant tower shield"},
                inspect_bags=False,
            )
        )

        self.assertEqual(result["equipped"][0]["slot"], "shield")
        self.assertNotIn("remove great sword", sent)
        self.assertEqual(self.db.get_equipped_gear("wield")[0]["item_name"], "a great two-handed sword")

    def test_unidentified_items_flagged_not_guessed_and_respects_resources(self) -> None:
        # Mage has `identify`, but mana is 10 < 20 reserve -> must NOT cast identify, must use fallback & flag!
        self.db.update_character_vitals(
            class_name="Mage",
            resource_type="m",
            resource_cur=10,
            resource_max=300,
        )
        self.db.upsert_skill("Mage", "Spell", 10, "identify", 95)

        sent: list[str] = []

        async def transport(cmd: str) -> list[str]:
            sent.append(cmd)
            if cmd == "examine orb":
                return ["It looks like a mysterious glowing orb."]
            if cmd == "compare orb":
                return ["You can't compare that right now."]
            if cmd == "value orb":
                return ["It looks valuable."]
            return []

        gate = CommandGate(self.db, transport, clock=self.clock)
        surv = SurvivalPlanner(self.db, gate, clock=self.clock)
        cat = CatalogueManager(self.db, gate, surv, clock=self.clock)
        eq = EquipmentManager(self.db, gate, surv, catalogue=cat, identify_mana_reserve=20)

        id_res = asyncio.run(eq.identify_item("orb", item_name_hint="a mysterious orb"))
        self.assertEqual(id_res["method"], "fallback_inspect")
        self.assertFalse(id_res["identified"])
        self.assertTrue(id_res["flagged_unidentified"])
        self.assertFalse(any(c.startswith("cast 'identify'") for c in sent))
        self.assertIn("examine orb", sent)

        # Scoring or trying to equip unidentified item MUST flag it and NOT guess stats!
        ev = eq.score_item(id_res["item_key"])
        self.assertFalse(ev.identified)
        self.assertFalse(ev.usable)
        self.assertEqual(ev.refusal_reason, "unidentified")
        equip_res = asyncio.run(eq.equip_if_upgrade("orb", id_res["item_key"]))
        self.assertFalse(equip_res["equipped"])
        self.assertEqual(equip_res["reason"], "unidentified_flagged")
        self.assertIn("a mysterious orb", self.db.get_kv("unidentified_items_flagged", []))


    def test_shop_buy_ambiguous_acknowledgement_does_not_retry_purchase(self) -> None:
        sent: list[str] = []

        async def transport(cmd: str) -> list[str]:
            sent.append(cmd)
            return ["Ok."]

        gate = CommandGate(self.db, transport, clock=self.clock)
        result, command, shop_closed = asyncio.run(
            execute_buy_exact(
                gate,
                "a fine electrum breastplate",
                "breastplate",
                cooldown_key="test:buy:ambiguous",
            )
        )

        self.assertIsNotNone(result)
        self.assertEqual(command, "buy 'fine electrum breastplate'")
        self.assertFalse(shop_closed)
        self.assertEqual(sent, ["buy 'fine electrum breastplate'"])

    def test_shop_buy_empty_response_does_not_retry_purchase(self) -> None:
        sent: list[str] = []

        async def transport(cmd: str) -> list[str]:
            sent.append(cmd)
            return []

        gate = CommandGate(self.db, transport, clock=self.clock)
        result, command, shop_closed = asyncio.run(
            execute_buy_exact(
                gate,
                "a fine electrum breastplate",
                "breastplate",
                cooldown_key="test:buy:empty",
            )
        )

        self.assertIsNotNone(result)
        self.assertEqual(command, "buy 'fine electrum breastplate'")
        self.assertFalse(shop_closed)
        self.assertEqual(sent, ["buy 'fine electrum breastplate'"])


    def test_shop_buy_rejects_generic_handoff_without_requested_item(self) -> None:
        async def transport(cmd: str) -> list[str]:
            return ["The shopkeeper hands you a receipt. You now have 100 gold."]

        self.db.update_character_vitals(total_copper=10_000)
        gate = CommandGate(self.db, transport, clock=self.clock)
        eq = EquipmentManager(self.db, gate, SurvivalPlanner(self.db, gate, clock=self.clock))
        result = asyncio.run(
            eq.buy_shop_item_guarded(
                "test-shop", "a sturdy leather backpack", "backpack",
                expected_price=50, currency="gold",
            )
        )
        self.assertFalse(result["bought"])
        self.assertEqual(result["reason"], "unconfirmed_buy_response")
        self.assertEqual(self.db.get_character_state()["total_copper"], 10_000)

    def test_shop_buy_rejects_receipt_for_requested_item(self) -> None:
        async def transport(cmd: str) -> list[str]:
            return ["The shopkeeper hands you a receipt for a sturdy leather backpack."]

        self.db.update_character_vitals(total_copper=10_000)
        gate = CommandGate(self.db, transport, clock=self.clock)
        eq = EquipmentManager(self.db, gate, SurvivalPlanner(self.db, gate, clock=self.clock))
        result = asyncio.run(eq.buy_shop_item_guarded(
            "test-shop", "a sturdy leather backpack", "backpack",
            expected_price=50, currency="gold",
        ))
        self.assertFalse(result["bought"])
        self.assertEqual(result["reason"], "unconfirmed_buy_response")
        self.assertEqual(self.db.get_character_state()["total_copper"], 10_000)

    def test_shopkeeper_handing_requested_item_confirms_purchase(self) -> None:
        async def transport(cmd: str) -> list[str]:
            return ["The shopkeeper hands you a sturdy leather backpack."]

        self.db.update_character_vitals(total_copper=10_000)
        gate = CommandGate(self.db, transport, clock=self.clock)
        eq = EquipmentManager(self.db, gate, SurvivalPlanner(self.db, gate, clock=self.clock))
        result = asyncio.run(
            eq.buy_shop_item_guarded(
                "test-shop", "a sturdy leather backpack", "backpack",
                expected_price=50, currency="gold",
            )
        )
        self.assertTrue(result["bought"])
        self.assertEqual(result["paid_copper"], 5_000)
        self.assertEqual(self.db.get_character_state()["total_copper"], 5_000)

    def test_shop_buy_confirmation_uses_actual_electrum_price(self) -> None:
        async def transport(cmd: str) -> list[str]:
            return ["You buy a sturdy leather backpack for 2 electrum."]

        self.db.update_character_vitals(total_copper=10_000)
        gate = CommandGate(self.db, transport, clock=self.clock)
        eq = EquipmentManager(self.db, gate, SurvivalPlanner(self.db, gate, clock=self.clock))
        result = asyncio.run(
            eq.buy_shop_item_guarded(
                "test-shop", "a sturdy leather backpack", "backpack",
                expected_price=50, currency="gold",
            )
        )
        self.assertTrue(result["bought"])
        self.assertEqual(result["paid_copper"], 100)
        self.assertEqual(self.db.get_character_state()["total_copper"], 9_900)


    def test_inventory_verification_accepts_keyword_when_catalogue_name_is_longer(self) -> None:
        async def transport(cmd: str) -> list[str]:
            return ["You are carrying (1/20):", "a leather backpack"]

        gate = CommandGate(self.db, transport, clock=self.clock)
        eq = EquipmentManager(self.db, gate, SurvivalPlanner(self.db, gate, clock=self.clock))
        result = asyncio.run(eq.verify_inventory_item("a sturdy leather backpack", "backpack"))
        self.assertTrue(result["verified"])

    def test_confirmed_purchase_without_price_marks_wallet_stale(self) -> None:
        async def transport(cmd: str) -> list[str]:
            return ["The shopkeeper hands you a sturdy leather backpack."]

        self.db.update_character_vitals(total_copper=10_000)
        gate = CommandGate(self.db, transport, clock=self.clock)
        eq = EquipmentManager(self.db, gate, SurvivalPlanner(self.db, gate, clock=self.clock))
        result = asyncio.run(eq.buy_shop_item_guarded(
            "test-shop", "a sturdy leather backpack", "backpack"
        ))
        self.assertTrue(result["bought"])
        self.assertTrue(result["wallet_reconciliation_required"])
        self.assertEqual(self.db.get_kv("wallet_reconciliation_required")["reason"], "purchase_price_unavailable")
        self.assertEqual(self.db.get_character_state()["total_copper"], 10_000)

    def test_purchase_is_blocked_while_wallet_reconciliation_is_pending(self) -> None:
        sent: list[str] = []
        async def transport(cmd: str) -> list[str]:
            sent.append(cmd)
            return ["The shopkeeper hands you a sturdy leather backpack."]

        self.db.set_kv("wallet_reconciliation_required", {"reason": "purchase_price_unavailable"})
        gate = CommandGate(self.db, transport, clock=self.clock)
        eq = EquipmentManager(self.db, gate, SurvivalPlanner(self.db, gate, clock=self.clock))
        result = asyncio.run(eq.buy_shop_item_guarded(
            "test-shop", "a sturdy leather backpack", "backpack", expected_price=50
        ))
        self.assertFalse(result["bought"])
        self.assertEqual(result["reason"], "wallet_reconciliation_required")
        self.assertEqual(sent, [])

    def test_shop_buy_parses_comma_separated_price(self) -> None:
        async def transport(cmd: str) -> list[str]:
            return ["You buy a sturdy leather backpack for 1,000 gold."]

        self.db.update_character_vitals(total_copper=200_000)
        gate = CommandGate(self.db, transport, clock=self.clock)
        eq = EquipmentManager(self.db, gate, SurvivalPlanner(self.db, gate, clock=self.clock))
        result = asyncio.run(eq.buy_shop_item_guarded(
            "test-shop", "a sturdy leather backpack", "backpack", expected_price=1
        ))
        self.assertTrue(result["bought"])
        self.assertEqual(result["paid_copper"], 100_000)
        self.assertEqual(self.db.get_character_state()["total_copper"], 100_000)

    def test_shop_buy_marks_wallet_stale_when_confirmed_cost_exceeds_cached_balance(self) -> None:
        async def transport(cmd: str) -> list[str]:
            return ["You buy a sturdy leather backpack for 2 gold."]

        self.db.update_character_vitals(total_copper=50)
        gate = CommandGate(self.db, transport, clock=self.clock)
        eq = EquipmentManager(self.db, gate, SurvivalPlanner(self.db, gate, clock=self.clock))
        result = asyncio.run(
            eq.buy_shop_item_guarded(
                "test-shop", "a sturdy leather backpack", "backpack",
                expected_price=1, currency="gold",
            )
        )
        self.assertTrue(result["bought"])
        self.assertTrue(result["wallet_reconciliation_required"])
        self.assertEqual(self.db.get_character_state()["total_copper"], 50)
        stale = self.db.get_kv("wallet_reconciliation_required")
        self.assertEqual(stale["paid_copper"], 200)
        self.assertEqual(stale["observed_balance"], 50)

    def test_forced_score_refresh_reconciles_wallet_even_when_stats_are_cached(self) -> None:
        sent: list[str] = []

        async def transport(cmd: str) -> list[str]:
            sent.append(cmd)
            return ["Name: Aldric", "Intelligence: 13", "Charisma: 13", "Total Copper: 5,000"]

        self.db.update_character_vitals(
            intelligence=13, charisma=13, total_copper=50
        )
        self.db.set_kv("wallet_reconciliation_required", {"reason": "stale"})
        gate = CommandGate(self.db, transport, clock=self.clock)
        supplies = SuppliesManager(self.db, gate, auto_seed=False, clock=self.clock)
        updates = asyncio.run(supplies.ensure_score_stats(force=True))
        self.assertEqual(sent, ["score"])
        self.assertEqual(updates["total_copper"], 5_000)
        self.assertEqual(self.db.get_character_state()["total_copper"], 5_000)
        self.assertIsNone(self.db.get_kv("wallet_reconciliation_required"))


    def test_inventory_verification_requires_item_in_fresh_server_response(self) -> None:
        sent: list[str] = []

        async def transport(cmd: str) -> list[str]:
            sent.append(cmd)
            return ["You are carrying (1/20):", "a fine electrum breastplate"]

        gate = CommandGate(self.db, transport, clock=self.clock)
        eq = EquipmentManager(self.db, gate, SurvivalPlanner(self.db, gate, clock=self.clock))
        result = asyncio.run(eq.verify_inventory_item("a fine electrum breastplate", "breastplate"))
        self.assertTrue(result["verified"])
        self.assertEqual(result["reason"], "item_present")
        self.assertEqual(sent, ["inventory"])

    def test_inventory_verification_does_not_trust_retained_snapshot_on_false_empty(self) -> None:
        self.db.set_inventory_snapshot([
            {"name": "a fine electrum breastplate", "keyword": "breastplate"}
        ])

        async def transport(cmd: str) -> list[str]:
            return ["You are carrying (1/20):", "Nothing."]

        gate = CommandGate(self.db, transport, clock=self.clock)
        eq = EquipmentManager(self.db, gate, SurvivalPlanner(self.db, gate, clock=self.clock))
        result = asyncio.run(eq.verify_inventory_item("a fine electrum breastplate", "breastplate"))
        self.assertFalse(result["verified"])
        self.assertEqual(result["reason"], "item_not_seen_in_inventory")


if __name__ == "__main__":
    unittest.main()
