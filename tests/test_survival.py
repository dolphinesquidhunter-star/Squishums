import asyncio
import tempfile
import unittest
from pathlib import Path

from dod_bot_pkg.command_gate import CommandGate, FailedActionError
from dod_bot_pkg.db import BotDatabase, SEED_FOOD_ITEMS
from dod_bot_pkg.survival import SurvivalPlanner


class FakeClock:
    def __init__(self, t: float = 1000.0) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t

    def advance(self, sec: float) -> None:
        self.t += sec


class TestSurvivalPlanner(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = BotDatabase(Path(self.tmp.name) / "test.db")
        self.clock = FakeClock()
        self.db.update_character_vitals(
            char_name="TestBot",
            class_name="Cleric",
            room_vnum=1716,
            room_title="Temple Square",
            room_area="Midgaard",
            room_key="1716::Temple Square::Midgaard",
            hp_cur=100,
            resource_type="m",
            resource_cur=120,
            inventory_count=1,
            last_prompt="[100/100hp 120/120m 200/200mv Room: <#1716> ] >",
        )

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def test_rest_threshold_ignores_other_classes_area_combat_history(self) -> None:
        gate = CommandGate(self.db, lambda c: asyncio.sleep(0, result=[]), clock=self.clock)
        planner = SurvivalPlanner(self.db, gate, clock=self.clock)
        self.db.update_character_vitals(
            char_name="TestBot", class_name="Cleric", level=20,
            room_area="Midgaard", hp_cur=80, hp_max=100,
            resource_cur=80, resource_max=120, resource_type="mana",
        )
        self.db.record_mob_encounter(
            mob_name="cleric training dummy", outcome="victory",
            player_level=20, player_max_hp=100, damage_taken=10,
            clean_damage_taken=10, measurement_confidence="clean",
            area="Midgaard",
        )
        self.db.update_character_vitals(char_name="TestBot", class_name="Ranger", level=1)
        self.db.record_mob_encounter(
            mob_name="ranger training dummy", outcome="victory",
            player_level=1, player_max_hp=100, damage_taken=95,
            clean_damage_taken=95, measurement_confidence="clean",
            area="Midgaard",
        )
        self.db.update_character_vitals(
            char_name="TestBot", class_name="Cleric", level=20,
            room_area="Midgaard", hp_cur=80, hp_max=100,
            resource_cur=80, resource_max=120, resource_type="mana",
        )
        # Area fallback must only use Cleric observations, not Ranger's 95 damage.
        result = planner.compute_rest_threshold()
        self.assertEqual(result["target_hp"], 40)
        self.assertFalse(result["needs_rest"])

    def test_rest_threshold_ignores_other_class_area_combat_logs(self) -> None:
        gate = CommandGate(self.db, lambda c: asyncio.sleep(0, result=[]), clock=self.clock)
        planner = SurvivalPlanner(self.db, gate, clock=self.clock)
        self.db.update_character_vitals(
            char_name="TestBot", class_name="Ranger", level=1,
            room_area="Midgaard", hp_cur=80, hp_max=100,
            resource_cur=80, resource_max=120, resource_type="mana",
        )
        self.db.insert_combat_log(
            mob_name="ranger dummy", room_key="r", room_vnum=1, area="Midgaard",
            actions=["kill"], damage_dealt_events=1, damage_taken=95,
            resource_type="mana", resource_used=110, resource_gained=0,
            time_to_kill_sec=5.0, rounds=2, xp_gained=10, result="victory",
        )
        self.db.update_character_vitals(
            char_name="TestBot", class_name="Cleric", level=20,
            room_area="Midgaard", hp_cur=80, hp_max=100,
            resource_cur=80, resource_max=120, resource_type="mana",
        )
        result = planner.compute_rest_threshold()
        self.assertEqual(result["target_hp"], 55)
        self.assertEqual(result["target_res"], 42)
        self.assertFalse(result["needs_rest"])

    def test_survival_state_isolated_when_switching_characters(self) -> None:
        original = {
            "thirst": 17.0,
            "updated_utc": 1_800_000_000.0,
            "refused_until_utc": 1_800_000_100.0,
        }
        self.db.set_kv("stomach_state", original)
        self.db.set_kv("blind_food_skip_until", {"bread": 1_800_000_100.0})
        self.db.set_kv("tend_mind_start_utc", 1_800_000_000.0)
        self.db.set_kv("tend_mind_backoff_until", 1_800_003_600.0)
        self.db.set_kv("last_tend_mind_resupply_utc", 1_800_000_000.0)
        self.db.set_kv("last_tend_mind_score_utc", 1_800_000_000.0)
        self.db.set_kv("favor_farming", True)
        self.db.set_kv("currency_breakdown", {"gold": 12})
        self.db.set_kv("last_fled_from_room_key", "1716::Temple Square::Midgaard")
        self.db.set_kv("ankheg_accept_corpse_risk", False)

        self.db.switch_active_character_snapshot("AltSurvivor")
        for key in (
            "stomach_state", "blind_food_skip_until", "tend_mind_start_utc",
            "tend_mind_backoff_until", "last_tend_mind_resupply_utc",
            "last_tend_mind_score_utc", "favor_farming", "currency_breakdown",
            "last_fled_from_room_key", "ankheg_accept_corpse_risk",
        ):
            self.assertIsNone(self.db.get_kv(key), key)

        self.db.set_kv("stomach_state", {"thirst": 45.0, "updated_utc": 1_800_000_000.0})
        self.db.switch_active_character_snapshot("TestBot")
        self.assertEqual(self.db.get_kv("stomach_state"), original)
        self.assertEqual(self.db.get_kv("blind_food_skip_until"), {"bread": 1_800_000_100.0})
        self.assertEqual(self.db.get_kv("tend_mind_start_utc"), 1_800_000_000.0)
        self.assertEqual(self.db.get_kv("tend_mind_backoff_until"), 1_800_003_600.0)
        self.assertEqual(self.db.get_kv("last_tend_mind_resupply_utc"), 1_800_000_000.0)
        self.assertEqual(self.db.get_kv("last_tend_mind_score_utc"), 1_800_000_000.0)
        self.assertTrue(self.db.get_kv("favor_farming"))
        self.assertEqual(self.db.get_kv("currency_breakdown"), {"gold": 12})
        self.assertEqual(self.db.get_kv("last_fled_from_room_key"), "1716::Temple Square::Midgaard")
        self.assertFalse(self.db.get_kv("ankheg_accept_corpse_risk"))

    def test_seeded_food_items_present(self) -> None:
        foods = {r["name"]: r["eat_keyword"] for r in self.db.get_food_items()}
        for name, kw, _ in SEED_FOOD_ITEMS:
            self.assertIn(name, foods)
            self.assertEqual(foods[name], kw)

    def test_20_attempts_eat_bread_without_item_sends_at_most_3_and_picks_next_source(self) -> None:
        sent: list[str] = []

        async def transport(cmd: str) -> list[str]:
            sent.append(cmd)
            if cmd == "eat bread":
                return ["You do not have that item."]
            if cmd == "inventory":
                return ["You are carrying:", "  a pickled herring"]
            if cmd == "eat herring":
                return ["You eat a pickled herring."]
            if cmd == "get apple":
                return ["You get a shiny apple."]
            if cmd == "eat apple":
                return ["You eat a shiny apple."]
            return []

        gate = CommandGate(self.db, transport, clock=self.clock)
        planner = SurvivalPlanner(self.db, gate, clock=self.clock)

        # 20 attempts at "eat bread" returning "You do not have that item."
        # Must send at most 3 before blocking/cooldown kicks in.
        for _ in range(20):
            try:
                asyncio.run(gate.send("eat bread"))
            except FailedActionError:
                pass

        eat_bread_sends = [c for c in sent if c == "eat bread"]
        self.assertLessEqual(len(eat_bread_sends), 3)
        self.assertGreaterEqual(len(eat_bread_sends), 1)

        # Planner now runs with stale candidate "bread" AND real food in inventory/room:
        # must skip blocked "eat bread" and choose another source (e.g. pickled herring / apple).
        res = asyncio.run(
            planner.satisfy_hunger(
                inventory_lines=["You are carrying:", "  a slice of wayfarer's bread", "  a pickled herring"],
                room_lines=["An apple lies here."],
                extra_eat_candidates=[("slice of wayfarer's bread", "bread")],
            )
        )
        self.assertTrue(res.satisfied)
        self.assertEqual(res.item_used, "pickled herring")
        self.assertIn("eat herring", res.commands_tried)
        # Bread still <= 3 sends (in fact cooldown prevents even retrying it)
        self.assertLessEqual(len([c for c in sent if c == "eat bread"]), 3)


    def test_practiced_create_food_precedes_local_shop_food(self) -> None:
        self.db.update_character_vitals(level=5, resource_type="mana", resource_cur=120, position="standing", in_combat=0)
        self.db.upsert_skill("Cleric", "Spell", 5, "create food", 90)
        self.db.upsert_character_skill(
            char_name="TestBot", class_name="Cleric", skill_type="Spell",
            skill_name="create food", unlocked_level=5, current_pct=90,
            adept_pct=90, category="survival",
        )
        sent: list[str] = []
        inv = ["You are carrying:", "  nothing."]

        async def transport(cmd: str) -> list[str]:
            sent.append(cmd)
            if cmd == "cast 'create food'":
                return ["a crusty loaf suddenly appears."]
            if cmd == "look":
                return ["Temple Square", "A crusty loaf lies here.", "[Exits: north]"]
            if cmd == "get loaf":
                inv[:] = ["You are carrying:", "  a crusty loaf"]
                return ["You get a crusty loaf."]
            if cmd == "inventory":
                return list(inv)
            if cmd == "eat loaf":
                return ["You eat a crusty loaf."]
            return ["Ok."]

        gate = CommandGate(self.db, transport, clock=self.clock)
        planner = SurvivalPlanner(self.db, gate, clock=self.clock)
        planner._local_affordable_food_offers = lambda room_key: [{
            "dist": 0, "step_dir": None, "room_key": self.db.get_character_state().get("room_key"),
            "item_name": "a red apple", "keyword": "apple", "price": 1,
            "currency": "copper", "price_copper": 1,
        }]
        result = asyncio.run(planner.satisfy_hunger(
            inventory_lines=["You are carrying:", "  nothing."], room_lines=[]
        ))
        self.assertTrue(result.satisfied, f"result={result!r}; sent={sent!r}")
        self.assertEqual(result.source_used, "create_food")
        self.assertIn("cast 'create food'", sent)
        self.assertNotIn("buy apple", sent)

    def test_local_shop_does_not_charge_or_eat_without_purchase_confirmation(self) -> None:
        self.db.update_character_vitals(total_copper=50, gold=0)
        sent: list[str] = []

        async def transport(cmd: str) -> list[str]:
            sent.append(cmd)
            if cmd.startswith("buy "):
                return ["Ok."]
            if cmd == "eat apple":
                return ["You eat an apple."]
            return []

        gate = CommandGate(self.db, transport, clock=self.clock)
        planner = SurvivalPlanner(self.db, gate, clock=self.clock)
        planner._local_affordable_food_offers = lambda room_key: [{
            "dist": 0, "step_dir": None, "room_key": self.db.get_character_state().get("room_key"),
            "item_name": "a red apple", "keyword": "apple", "price": 1,
            "currency": "copper", "price_copper": 1,
        }]

        result = asyncio.run(planner.satisfy_hunger(
            inventory_lines=["You are carrying:", "  nothing."],
            room_lines=[],
            allow_remote_resupply=False,
        ))
        self.assertFalse(result.satisfied)
        self.assertFalse(any(cmd == "eat apple" for cmd in sent))
        self.assertEqual(int(self.db.get_character_state().get("total_copper") or 0), 50)

    def test_remote_water_shop_does_not_charge_or_drink_unconfirmed_purchase(self) -> None:
        self.db.update_character_vitals(total_copper=50, gold=0)
        sent: list[str] = []

        async def transport(cmd: str) -> list[str]:
            sent.append(cmd)
            if cmd == "list":
                return ["5 copper a waterskin"]
            if cmd == "buy waterskin":
                return ["Ok."]
            return []

        gate = CommandGate(self.db, transport, clock=self.clock)
        planner = SurvivalPlanner(self.db, gate, clock=self.clock)
        planner.find_nearest_resupply_destination = lambda need, **kwargs: {
            "need": "water", "kind": "shop",
            "room_key": self.db.get_character_state().get("room_key"),
            "keyword": "waterskin", "item_name": "a waterskin",
            "price": 1, "currency": "copper",
        }
        async def arrive(*args, **kwargs):
            return True, False
        planner._travel_to_room_safe = arrive

        result = asyncio.run(planner.resupply_remote_needs(
            ["water"], return_to_origin=False,
        ))
        self.assertIn("purchase_unconfirmed", result["failed"]["water"])
        self.assertNotIn("drink waterskin", sent)
        self.assertEqual(int(self.db.get_character_state().get("total_copper") or 0), 50)

    def test_remote_heal_shop_requires_live_listing_and_purchase_confirmation(self) -> None:
        self.db.update_character_vitals(total_copper=50, gold=0)
        sent: list[str] = []

        async def transport(cmd: str) -> list[str]:
            sent.append(cmd)
            if cmd == "list":
                return ["5 copper a healing scroll"]
            if cmd == "buy scroll":
                return ["Ok."]
            return []

        gate = CommandGate(self.db, transport, clock=self.clock)
        planner = SurvivalPlanner(self.db, gate, clock=self.clock)
        planner.find_nearest_resupply_destination = lambda need, **kwargs: {
            "need": "heal", "kind": "shop",
            "room_key": self.db.get_character_state().get("room_key"),
            "keyword": "scroll", "item_name": "a healing scroll",
            "price": 1, "currency": "copper",
        }
        async def arrive(*args, **kwargs):
            return True, False
        planner._travel_to_room_safe = arrive

        result = asyncio.run(planner.resupply_remote_needs(["heal"], return_to_origin=False))
        self.assertEqual(result["failed"]["heal"], "purchase_unconfirmed")
        self.assertEqual(int(self.db.get_character_state().get("total_copper") or 0), 50)

    def test_remote_light_shop_requires_live_listing_and_purchase_confirmation(self) -> None:
        self.db.update_character_vitals(total_copper=50, gold=0)
        sent: list[str] = []

        async def transport(cmd: str) -> list[str]:
            sent.append(cmd)
            if cmd == "list":
                return ["5 copper a lantern"]
            if cmd == "buy lantern":
                return ["Ok."]
            return []

        gate = CommandGate(self.db, transport, clock=self.clock)
        planner = SurvivalPlanner(self.db, gate, clock=self.clock)
        planner.find_nearest_resupply_destination = lambda need, **kwargs: {
            "need": "light", "kind": "shop",
            "room_key": self.db.get_character_state().get("room_key"),
            "keyword": "lantern", "item_name": "a lantern",
            "price": 1, "currency": "copper",
        }
        async def arrive(*args, **kwargs):
            return True, False
        planner._travel_to_room_safe = arrive

        result = asyncio.run(planner.resupply_remote_needs(["light"], return_to_origin=False))
        self.assertEqual(result["failed"]["light"], "purchase_unconfirmed")
        self.assertNotIn("hold lantern", sent)
        self.assertEqual(int(self.db.get_character_state().get("total_copper") or 0), 50)

    def test_live_shop_offer_uses_current_list_price_and_requires_current_room(self) -> None:
        room_key = self.db.get_character_state().get("room_key")
        sent: list[str] = []

        async def transport(cmd: str) -> list[str]:
            sent.append(cmd)
            if cmd == "list":
                return ["5 copper an apple"]
            return []

        gate = CommandGate(self.db, transport, clock=self.clock)
        planner = SurvivalPlanner(self.db, gate, clock=self.clock)
        offer = asyncio.run(planner._verify_live_shop_offer(room_key, "an apple"))
        self.assertEqual(offer, {"item_name": "an apple", "price": 5, "currency": "copper"})
        self.assertEqual(sent, ["list"])

        self.db.update_character_vitals(room_key="different-room")
        missing = asyncio.run(planner._verify_live_shop_offer(room_key, "an apple"))
        self.assertIsNone(missing)
        self.assertEqual(sent, ["list"])

    def test_live_shop_offer_normalizes_article_before_matching(self) -> None:
        room_key = self.db.get_character_state().get("room_key")

        async def transport(cmd: str) -> list[str]:
            if cmd == "list":
                return ["5 copper an apple"]
            return []

        gate = CommandGate(self.db, transport, clock=self.clock)
        planner = SurvivalPlanner(self.db, gate, clock=self.clock)
        offer = asyncio.run(planner._verify_live_shop_offer(room_key, "apple"))
        self.assertIsNotNone(offer)
        self.assertEqual(offer["price"], 5)

    def test_live_shop_offer_rejects_room_change_during_list(self) -> None:
        room_key = self.db.get_character_state().get("room_key")

        async def transport(cmd: str) -> list[str]:
            if cmd == "list":
                self.db.update_character_vitals(room_key="different-room")
                return ["5 copper an apple"]
            return []

        gate = CommandGate(self.db, transport, clock=self.clock)
        planner = SurvivalPlanner(self.db, gate, clock=self.clock)
        offer = asyncio.run(planner._verify_live_shop_offer(room_key, "an apple"))
        self.assertIsNone(offer)

    def test_live_shop_offer_rejects_missing_or_changed_stock(self) -> None:
        room_key = self.db.get_character_state().get("room_key")

        async def transport(cmd: str) -> list[str]:
            if cmd == "list":
                return ["5 copper a loaf of bread"]
            return []

        gate = CommandGate(self.db, transport, clock=self.clock)
        planner = SurvivalPlanner(self.db, gate, clock=self.clock)
        offer = asyncio.run(planner._verify_live_shop_offer(room_key, "an apple"))
        self.assertIsNone(offer)

    def test_hilorex_and_room_and_auto_learn_food(self) -> None:
        sent: list[str] = []
        inv_state = ["You are carrying:", "  nothing."]

        async def transport(cmd: str) -> list[str]:
            sent.append(cmd)
            if cmd == "inventory":
                return list(inv_state)
            if cmd == "say I need food":
                inv_state[:] = ["You are carrying:", "  a crusty loaf"]
                return ["Avatar of Hilorex says 'OK.'", "a crusty loaf suddenly appears."]
            if cmd == "eat loaf":
                return ["You eat a crusty loaf."]
            return []

        gate = CommandGate(self.db, transport, clock=self.clock)
        planner = SurvivalPlanner(self.db, gate, clock=self.clock)

        res = asyncio.run(
            planner.satisfy_hunger(
                inventory_lines=["You are carrying:", "  nothing."],
                room_lines=["The Avatar of Hilorex stands here watching over newcomers."],
            )
        )
        self.assertTrue(res.satisfied)
        self.assertEqual(res.source_used, "hilorex")
        self.assertIn("say I need food", sent)
        self.assertIn("eat loaf", sent)

        # Verify newly eaten food was auto-learned into food_items
        foods = {r["name"]: r for r in self.db.get_food_items()}
        self.assertIn("crusty loaf", foods)
        self.assertEqual(foods["crusty loaf"]["eat_keyword"], "loaf")

    def test_water_planner_never_repeats_failed_option(self) -> None:
        self.db.update_character_vitals(level=5)
        self.db.upsert_skill("Cleric", "Spell", 5, "create spring", 90)
        self.db.upsert_character_skill(
            char_name="TestBot", class_name="Cleric", skill_type="Spell",
            skill_name="create spring", unlocked_level=5, current_pct=90, adept_pct=90, category="survival",
        )
        sent: list[str] = []

        async def transport(cmd: str) -> list[str]:
            sent.append(cmd)
            if cmd == "drink fountain":
                return ["You don't see that here."]
            if cmd == "cast 'create spring'":
                return ["A mystical spring flows from the ground."]
            if cmd == "drink spring":
                return ["You drink deeply from the cool spring."]
            if cmd == "inventory":
                return ["You are carrying:", "  nothing."]
            return []

        gate = CommandGate(self.db, transport, clock=self.clock)
        planner = SurvivalPlanner(self.db, gate, clock=self.clock)

        res1 = asyncio.run(
            planner.satisfy_thirst(
                room_lines=["A fancy stone fountain spouts water here."],
                inventory_lines=["You are carrying:", "  nothing."],
            )
        )
        self.assertTrue(res1.satisfied)
        self.assertEqual(res1.source_used, "create_spring")
        self.assertEqual(sent.count("drink fountain"), 1)

        # Second call immediately during cooldown: must NOT retry failed drink fountain
        res2 = asyncio.run(
            planner.satisfy_thirst(
                room_lines=["A fancy stone fountain spouts water here."],
                inventory_lines=["You are carrying:", "  nothing."],
            )
        )
        self.assertTrue(res2.satisfied)
        self.assertEqual(sent.count("drink fountain"), 1)
        # No bare "drink" ever sent
        self.assertNotIn("drink", sent)

    def test_bp_buffer_and_corpse_timer(self) -> None:
        self.db.update_character_vitals(
            class_name="Vampire",
            race="Vampire",
            resource_type="bp",
            resource_cur=17,
            resource_max=100,
        )
        gate = CommandGate(self.db, lambda c: asyncio.sleep(0, result=[]), clock=self.clock)
        planner = SurvivalPlanner(self.db, gate, clock=self.clock, bp_safety_buffer=15)

        ok, reason = planner.can_spend_bp(2)
        self.assertFalse(ok)
        self.assertIn("bp_buffer_guard", reason or "")

        self.db.update_character_vitals(resource_cur=25)
        ok2, _ = planner.can_spend_bp(2)
        self.assertTrue(ok2)

        planner.start_corpse_timer(room_vnum=1716)
        self.clock.advance(120.0)
        rem = planner.corpse_time_remaining()
        self.assertIsNotNone(rem)
        self.assertAlmostEqual(rem, 780.0, places=1)
        planner.clear_corpse_timer()
        self.assertIsNone(planner.corpse_time_remaining())

    def test_recall_point_selection_short_time_supplication_and_help_bp_learning(self) -> None:
        r_far = self.db.upsert_room(100, "Far Citadel", "North")
        r_mid = self.db.upsert_room(101, "Gate Road", "North")
        r_near = self.db.upsert_room(200, "Near Shrine", "Fen")
        r_hunt = self.db.upsert_room(201, "Hunting Grounds", "Fen")
        self.db.upsert_room_exit(r_far, "south", to_room_key=r_mid, to_vnum=101, verified=True)
        self.db.upsert_room_exit(r_mid, "south", to_room_key=r_near, to_vnum=200, verified=True)
        self.db.upsert_room_exit(r_near, "east", to_room_key=r_hunt, to_vnum=201, verified=True)

        sent: list[str] = []

        async def transport(cmd: str) -> list[str]:
            sent.append(cmd)
            if cmd == "help recall":
                return ["Syntax: recall [city|shrine]", "Select from multiple recall points."]
            if cmd == "help supplicate":
                return ["Syntax: supplicate corpse", "Summons your corpse to you."]
            if cmd == "supplicate corpse":
                return ["Your deity returns your corpse to your feet!"]
            if cmd == "get all corpse":
                return ["You get a cloak from the corpse of TestBot."]
            if cmd == "wear all":
                return ["You wear a cloak."]
            return []

        gate = CommandGate(self.db, transport, clock=self.clock)
        planner = SurvivalPlanner(self.db, gate, clock=self.clock)

        # Learn bp refill from help text for Vampire
        learned = planner.learn_refill_methods_from_help(
            "Vampire", "FEED: Vampires feed on victims to restore blood points (bp)."
        )
        self.assertIn("feed", learned)
        self.assertIn("feed", planner.get_preferred_bp_refill_commands("Vampire"))

        # Pick nearest recall point (200 Near Shrine is 1 step from 201 vs 3 steps from 100)
        sel = planner.select_nearest_recall_point(
            r_hunt,
            {"far": r_far, "near": r_near},
            help_recall_text="Syntax: recall <point>\nSelect multiple recall points.",
        )
        self.assertIsNotNone(sel)
        assert sel is not None
        self.assertEqual(sel[0], "near")
        self.assertEqual(sel[2], 1)

        # When time remaining is short (< 180s), use deity supplication automatically!
        planner.start_corpse_timer(room_vnum=201, room_key=r_hunt)
        self.clock.advance(800.0)  # only 100s remaining out of 900s!
        res = asyncio.run(
            planner.recover_corpse(
                r_hunt,
                r_far,
                recall_points={"far": r_far, "near": r_near},
                short_time_threshold_sec=180.0,
            )
        )
        self.assertEqual(res["outcome"], "recovered")
        self.assertEqual(res["method"], "supplicate")
        self.assertIn("supplicate corpse", sent)

    def test_corpse_timer_survives_restart_and_handles_legacy_monotonic_records(self) -> None:
        import time as _time

        wall = FakeClock(1_750_000_000.0)
        mono1 = FakeClock(60_000.0)
        gate1 = CommandGate(self.db, lambda c: asyncio.sleep(0, result=[]), clock=mono1)
        planner1 = SurvivalPlanner(self.db, gate1, clock=mono1, wall_clock=wall)

        deadline = planner1.start_corpse_timer(room_vnum=1716, room_key="1716::Temple Square::Midgaard")
        self.assertAlmostEqual(deadline, 1_750_000_900.0, places=2)
        stored = self.db.get_kv("corpse_recovery")
        self.assertIn("deadline_utc", stored)
        self.assertNotIn("deadline_clock", stored)

        # Simulated process restart: monotonic clock resets from 60,000 -> 3.0
        mono2 = FakeClock(3.0)
        wall.advance(180.0)
        gate2 = CommandGate(self.db, lambda c: asyncio.sleep(0, result=[]), clock=mono2)
        planner2 = SurvivalPlanner(self.db, gate2, clock=mono2, wall_clock=wall)
        rem = planner2.corpse_time_remaining()
        self.assertIsNotNone(rem)
        self.assertAlmostEqual(rem, 720.0, places=1)

        wall.advance(725.0)
        self.assertEqual(planner2.corpse_time_remaining(), 0.0)

        # Legacy monotonic-only record (deadline_clock=1000.0) must NEVER match mono2=3.0 or extend deadline
        self.db.set_kv(
            "corpse_recovery",
            {
                "active": True,
                "death_clock": 100.0,
                "deadline_clock": 1000.0,
                "room_vnum": 1716,
            },
        )
        self.assertEqual(planner2.corpse_time_remaining(), 0.0)

        # Inflated/corrupt future deadline_utc must never extend beyond 900s recovery budget
        self.db.set_kv(
            "corpse_recovery",
            {
                "active": True,
                "death_utc": wall() - 100.0,
                "deadline_utc": wall() + 999_999.0,
                "room_vnum": 1716,
            },
        )
        self.assertAlmostEqual(planner2.corpse_time_remaining(), 800.0, places=1)

        # Production default clock=time.monotonic stores UTC epoch >= 1e9
        planner_prod = SurvivalPlanner(self.db, gate2, clock=_time.monotonic)
        prod_dl = planner_prod.start_corpse_timer(room_vnum=1716)
        self.assertGreaterEqual(prod_dl, 1_000_000_000.0)


if __name__ == "__main__":
    unittest.main()
