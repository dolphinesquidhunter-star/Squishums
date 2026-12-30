import asyncio
import tempfile
import unittest
from pathlib import Path

from dod_bot_pkg.command_gate import CommandGate, FailedActionError
from dod_bot_pkg.db import BotDatabase, SEED_FOOD_ITEMS
from dod_bot_pkg.survival import SurvivalPlanner


class TestWakeStandConfirmation(unittest.TestCase):
    def test_wake_stand_requires_explicit_success_text(self) -> None:
        self.assertTrue(SurvivalPlanner._wake_or_stand_confirmed(["You wake and climb to your feet."]))
        self.assertTrue(SurvivalPlanner._wake_or_stand_confirmed(["You are already standing."]))
        self.assertFalse(SurvivalPlanner._wake_or_stand_confirmed(["Ok."]))
        self.assertFalse(SurvivalPlanner._wake_or_stand_confirmed(["You fail to wake."]))
        self.assertFalse(SurvivalPlanner._wake_or_stand_confirmed(["Huh?"]))

    def test_rest_confirmation_is_separate_and_explicit(self) -> None:
        self.assertTrue(SurvivalPlanner._rest_confirmed(["You sit down and rest your tired bones."]))
        self.assertTrue(SurvivalPlanner._rest_confirmed(["You are already resting."]))
        self.assertFalse(SurvivalPlanner._rest_confirmed(["Ok."]))
        self.assertFalse(SurvivalPlanner._rest_confirmed(["You are too stunned to rest."]))

    def test_sleep_confirmation_is_explicit(self) -> None:
        self.assertTrue(SurvivalPlanner._sleep_confirmed(["You go to sleep."]))
        self.assertTrue(SurvivalPlanner._sleep_confirmed(["You are already sleeping."]))
        self.assertFalse(SurvivalPlanner._sleep_confirmed(["Ok."]))
        self.assertFalse(SurvivalPlanner._sleep_confirmed(["You are too feverish to sleep."]))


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

    def test_generic_sleep_and_rest_acknowledgements_do_not_change_posture(self) -> None:
        self.db.update_character_vitals(position="standing")
        sent: list[str] = []

        async def transport(cmd: str) -> list[str]:
            sent.append(cmd)
            return ["Ok."]

        gate = CommandGate(self.db, transport, clock=self.clock)
        surv = SurvivalPlanner(self.db, gate, clock=self.clock)
        result = asyncio.run(surv.rest_or_sleep_safe(prefer_sleep=True))
        self.assertEqual(sent, ["sleep", "rest"])
        self.assertEqual(result["mode"], "unconfirmed")
        self.assertFalse(result["rest_confirmed"])
        self.assertEqual(self.db.get_character_state().get("position"), "standing")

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

    def test_create_spring_is_not_cast_in_combat_when_slist_minpos_is_resting(self) -> None:
        self.db.update_character_vitals(level=5, position="fighting", in_combat=1)
        self.db.upsert_skill("Cleric", "Spell", 5, "create spring", 90, min_pos="resting")
        self.db.upsert_character_skill(
            char_name="TestBot", class_name="Cleric", skill_type="Spell",
            skill_name="create spring", unlocked_level=5, current_pct=90,
            adept_pct=90, category="survival",
        )
        sent: list[str] = []

        async def transport(cmd: str) -> list[str]:
            sent.append(cmd)
            return ["You cannot do that right now."]

        planner = SurvivalPlanner(self.db, CommandGate(self.db, transport, clock=self.clock), clock=self.clock)
        result = asyncio.run(planner.satisfy_thirst(room_lines=[], inventory_lines=["Nothing."]))
        self.assertFalse(result.satisfied)
        self.assertNotIn("cast 'create spring'", sent)

    def test_create_spring_is_never_cast_while_sleeping(self) -> None:
        self.db.update_character_vitals(level=5, position="sleeping", in_combat=0)
        self.db.upsert_skill("Cleric", "Spell", 5, "create spring", 90, min_pos="sleeping")
        self.db.upsert_character_skill(
            char_name="TestBot", class_name="Cleric", skill_type="Spell",
            skill_name="create spring", unlocked_level=5, current_pct=90,
            adept_pct=90, category="survival",
        )
        sent: list[str] = []

        async def transport(cmd: str) -> list[str]:
            sent.append(cmd)
            return ["You are asleep."]

        planner = SurvivalPlanner(self.db, CommandGate(self.db, transport, clock=self.clock), clock=self.clock)
        result = asyncio.run(planner.satisfy_thirst(room_lines=[], inventory_lines=["Nothing."]))
        self.assertFalse(result.satisfied)
        self.assertNotIn("cast 'create spring'", sent)

    def test_create_spring_is_not_cast_in_combat_when_slist_minpos_is_missing(self) -> None:
        self.db.update_character_vitals(level=5, position="fighting", in_combat=1)
        self.db.upsert_skill("Cleric", "Spell", 5, "create spring", 90)
        self.db.upsert_character_skill(
            char_name="TestBot", class_name="Cleric", skill_type="Spell",
            skill_name="create spring", unlocked_level=5, current_pct=90,
            adept_pct=90, category="survival",
        )
        sent: list[str] = []

        async def transport(cmd: str) -> list[str]:
            sent.append(cmd)
            return ["You cannot do that right now."]

        planner = SurvivalPlanner(self.db, CommandGate(self.db, transport, clock=self.clock), clock=self.clock)
        result = asyncio.run(planner.satisfy_thirst(room_lines=[], inventory_lines=["Nothing."]))
        self.assertFalse(result.satisfied)
        self.assertNotIn("cast 'create spring'", sent)

    def test_water_planner_never_repeats_failed_option(self) -> None:
        self.db.update_character_vitals(level=5, position="standing", in_combat=0)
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
