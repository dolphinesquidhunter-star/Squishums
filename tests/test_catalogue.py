import asyncio
import tempfile
import unittest
from pathlib import Path

from dod_bot_pkg.catalogue import CatalogueManager, parse_shop_list_output
from dod_bot_pkg.command_gate import CommandGate, FailedActionError
from dod_bot_pkg.db import BotDatabase
from dod_bot_pkg.survival import SurvivalPlanner


class FakeClock:
    def __init__(self, t: float = 500.0) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t

    def advance(self, sec: float) -> None:
        self.t += sec


class TestCatalogue(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = BotDatabase(Path(self.tmp.name) / "test.db")
        self.clock = FakeClock()
        self.db.update_character_vitals(
            char_name="CatTester",
            class_name="Mage",
            level=25,
            hp_cur=300,
            hp_max=300,
            resource_type="m",
            resource_cur=400,
            resource_max=400,
            room_vnum=2100,
            room_title="Marsh Bank",
            room_area="Sunken Fen",
            room_key="2100::Marsh Bank::Sunken Fen",
        )

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def test_replay_5_kill_log_mobs_spawns_drops_and_no_coin_items(self) -> None:
        gate = CommandGate(self.db, lambda c: asyncio.sleep(0, result=[]), clock=self.clock)
        surv = SurvivalPlanner(self.db, gate, clock=self.clock)
        cat = CatalogueManager(self.db, gate, surv, clock=self.clock)

        five_kill_log = [
            # Kill 1: a big eel (drops coins + eel fin)
            "Your slash hits a big eel!",
            "[300/300hp 400/400m 200/200mv Room: <#2100> ] >",
            "a big eel's tail slap bruises you.",
            "<285/300hp 400/400m 200mv 1000/5000 0 >[dusk]",
            "a big eel is DEAD!!",
            "You receive 450 experience points.",
            "You get 25 gold pieces from the corpse of a big eel.",
            "You get a slimy eel fin from the corpse of a big eel.",
            # Kill 2: a bog rat (aggro initiated)
            "a bog rat's bite scratches you.",
            "a bog rat is DEAD!!",
            "You receive 300 experience points.",
            "You get 12 silver pieces from the corpse of a bog rat.",
            "the corpse of a bog rat holds: 5 copper coins, a ragged fur pelt.",
            # Kill 3: a big eel
            "Your slash decimates a big eel!",
            "a big eel is DEAD!!",
            "You receive 470 experience points.",
            "You get a slimy eel fin from the corpse of a big eel.",
            # Kill 4: a swamp toad
            "Your slash hits a swamp toad!",
            "a swamp toad is DEAD!!",
            "You receive 220 experience points.",
            "You get 40 gold coins from the corpse of a swamp toad.",
            # Kill 5: a mud crab
            "Your slash hits a mud crab!",
            "a mud crab is DEAD!!",
            "You receive 510 experience points.",
            "You get a cracked crab shell from the corpse of a mud crab.",
        ]

        summary = cat.process_game_lines(five_kill_log)
        self.assertEqual(summary["kills"], 5)

        kill_rows = self.db.conn.execute("SELECT * FROM kill_history").fetchall()
        self.assertEqual(len(kill_rows), 5)

        # Verify mob_xp_baselines updated (a big eel avg (450+470)/2 = 460)
        eel_xp = self.db.conn.execute(
            "SELECT avg_xp, samples FROM mob_xp_baselines WHERE mob_name = 'a big eel'"
        ).fetchone()
        self.assertEqual(eel_xp["samples"], 2)
        self.assertAlmostEqual(eel_xp["avg_xp"], 460.0)

        # Verify mob_spawns recorded
        spawns = self.db.conn.execute("SELECT * FROM mob_spawns").fetchall()
        self.assertGreaterEqual(len(spawns), 4)

        # Verify aggro flagged for bog rat (hit first)
        rat = self.db.conn.execute("SELECT aggro FROM mobs WHERE name = 'a bog rat'").fetchone()
        self.assertEqual(rat["aggro"], 1)

        # Verify drops stored AND coins NEVER stored as items or drops
        drops = self.db.conn.execute("SELECT mob_name, item_name, drop_count FROM mob_drops").fetchall()
        drop_map = {(r["mob_name"], r["item_name"]): r["drop_count"] for r in drops}
        self.assertEqual(drop_map[("a big eel", "a slimy eel fin")], 2)
        self.assertEqual(drop_map[("a bog rat", "a ragged fur pelt")], 1)
        self.assertEqual(drop_map[("a mud crab", "a cracked crab shell")], 1)
        for _, item_name in drop_map:
            self.assertNotIn("gold", item_name.lower())
            self.assertNotIn("silver", item_name.lower())
            self.assertNotIn("copper", item_name.lower())
        item_rows = self.db.conn.execute("SELECT name FROM items").fetchall()
        for r in item_rows:
            self.assertNotIn("coin", r["name"].lower())

    def test_identify_parses_container_and_flags_unrecognized_lines(self) -> None:
        self.db.upsert_skill("Mage", "Spell", 10, "identify", 95)
        self.db.upsert_character_skill(
            char_name="CatTester", class_name="Mage", skill_type="Spell",
            skill_name="identify", unlocked_level=10, current_pct=95, adept_pct=95, category="utility",
        )

        async def transport(cmd: str) -> list[str]:
            if cmd == "cast 'identify' portal":
                return [
                    "Object 'portal of scarlet knights' is container.",
                    "Special properties: glow magic",
                    "Its weight is 4, value is 2500, and level is 30.",
                    "portal of scarlet knights appears to be of a giant capacity.",
                    "Affects intelligence by 2.",
                    "Wear locations: hold",
                    "Bizarre cosmic anomaly shimmer signature 99-XYZ!",
                ]
            return []

        gate = CommandGate(self.db, transport, clock=self.clock)
        surv = SurvivalPlanner(self.db, gate, clock=self.clock)
        cat = CatalogueManager(self.db, gate, surv, clock=self.clock)

        res = asyncio.run(cat.identify_or_inspect_item("portal"))
        self.assertEqual(res["method"], "identify")
        self.assertTrue(res["flagged"])
        self.assertEqual(res["unknown_count"], 1)

        row = self.db.conn.execute(
            "SELECT * FROM items WHERE item_key = ?", (res["item_key"],)
        ).fetchone()
        self.assertEqual(row["name"], "portal of scarlet knights")
        self.assertEqual(row["item_type"], "container")
        self.assertEqual(row["capacity"], "giant")
        self.assertEqual(row["weight"], 4)
        self.assertEqual(row["value"], 2500)
        self.assertEqual(row["level"], 30)
        self.assertEqual(row["unrecognized_lines_flagged"], 1)
        self.assertIn("Bizarre cosmic anomaly shimmer signature 99-XYZ!", row["raw_identify_text"])

        unk = self.db.conn.execute(
            "SELECT plain_text FROM unknown_lines WHERE context_mode = 'catalogue_identify'"
        ).fetchall()
        self.assertTrue(any("Bizarre cosmic anomaly" in r["plain_text"] for r in unk))

    def test_vampire_demon_never_casts_identify_below_bp_buffer(self) -> None:
        self.db.update_character_vitals(
            char_name="Dracul",
            class_name="Vampire",
            race="Vampire",
            resource_type="bp",
            resource_cur=16,  # buffer is 15, identify costs 2 -> remaining 14 <= 15 (BLOCKED!)
            resource_max=100,
        )
        self.db.upsert_skill("Vampire", "Spell", 15, "identify", 95)

        sent: list[str] = []

        async def transport(cmd: str) -> list[str]:
            sent.append(cmd)
            if cmd.startswith("examine "):
                return ["It looks like an ornate dagger."]
            if cmd.startswith("value "):
                return ["A shopkeeper might pay 300 gold for it."]
            return []

        gate = CommandGate(self.db, transport, clock=self.clock)
        surv = SurvivalPlanner(self.db, gate, clock=self.clock, bp_safety_buffer=15)
        cat = CatalogueManager(self.db, gate, surv, clock=self.clock, identify_bp_cost=2)

        res = asyncio.run(cat.identify_or_inspect_item("dagger", item_name_hint="ornate dagger"))
        self.assertEqual(res["method"], "fallback_inspect")
        self.assertIn("bp_buffer_guard", res["reason"])
        self.assertFalse(any(c.startswith("cast 'identify'") for c in sent))
        self.assertIn("examine dagger", sent)

    def test_shop_list_parser_accepts_comma_separated_prices(self) -> None:
        rows, unknown = parse_shop_list_output([
            "[18 1,000 gold] a fine breastplate",
            "2) [Lv 18] 1,000 gold a fine helm",
            "[18] 1,000 gold a fine shield",
        ])
        self.assertEqual(unknown, [])
        self.assertEqual([row["price"] for row in rows], [1000, 1000, 1000])

    def test_shop_listing_stored(self) -> None:
        async def transport(cmd: str) -> list[str]:
            if cmd == "list":
                return [
                    "[Lv  Price] Item",
                    "[ 1    50 gold] ( 10) a slice of wayfarer's bread",
                    "[ 5   250 gold] a steel longsword",
                ]
            return []

        gate = CommandGate(self.db, transport, clock=self.clock)
        surv = SurvivalPlanner(self.db, gate, clock=self.clock)
        cat = CatalogueManager(self.db, gate, surv, clock=self.clock)

        res = asyncio.run(cat.catalogue_shop("Marcus the Armorer"))
        self.assertEqual(res["count"], 2)
        rows = self.db.conn.execute("SELECT * FROM shop_items ORDER BY price ASC").fetchall()
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["item_name"], "a slice of wayfarer's bread")
        self.assertEqual(rows[0]["price"], 50)
        self.assertEqual(rows[1]["item_name"], "a steel longsword")
        self.assertEqual(rows[1]["price"], 250)


    def test_shop_listing_refresh_removes_missing_items_and_old_prices(self) -> None:
        calls = 0

        async def transport(cmd: str) -> list[str]:
            nonlocal calls
            if cmd != "list":
                return []
            calls += 1
            if calls == 1:
                return [
                    "[Lv Price] Item",
                    "[ 1 50 gold] a loaf of bread",
                    "[ 1 2 copper] a waterskin",
                ]
            return [
                "[Lv Price] Item",
                "[ 1 60 gold] a loaf of bread",
            ]

        gate = CommandGate(self.db, transport, clock=self.clock)
        cat = CatalogueManager(self.db, gate, SurvivalPlanner(self.db, gate, clock=self.clock))
        first = asyncio.run(cat.catalogue_shop("Theodore Dobbins"))
        self.assertEqual(first["count"], 2)
        second = asyncio.run(cat.catalogue_shop("Theodore Dobbins"))
        self.assertEqual(second["count"], 1)

        rows = self.db.conn.execute(
            "SELECT item_name, price FROM shop_items ORDER BY item_name, price"
        ).fetchall()
        self.assertEqual([(row["item_name"], row["price"]) for row in rows], [("a loaf of bread", 60)])

    def test_partial_shop_listing_preserves_unparsed_prior_stock(self) -> None:
        calls = 0

        async def transport(cmd: str) -> list[str]:
            nonlocal calls
            if cmd != "list":
                return []
            calls += 1
            if calls == 1:
                return [
                    "[Lv Price] Item",
                    "[ 1 50 gold] a loaf of bread",
                    "[ 1 2 copper] a waterskin",
                ]
            return [
                "[Lv Price] Item",
                "[ 1 60 gold] a loaf of bread",
                "A strange stock line the parser does not understand.",
            ]

        gate = CommandGate(self.db, transport, clock=self.clock)
        cat = CatalogueManager(self.db, gate, SurvivalPlanner(self.db, gate, clock=self.clock))
        asyncio.run(cat.catalogue_shop("Theodore Dobbins"))
        refreshed = asyncio.run(cat.catalogue_shop("Theodore Dobbins"))
        self.assertEqual(refreshed["unknown_count"], 1)

        rows = self.db.conn.execute(
            "SELECT item_name, price FROM shop_items ORDER BY item_name, price"
        ).fetchall()
        self.assertEqual(
            [(row["item_name"], row["price"]) for row in rows],
            [("a loaf of bread", 50), ("a loaf of bread", 60), ("a waterskin", 2)],
        )


    def test_lowest_coverage_sweep_respects_area_level_requirements(self) -> None:
        gate = CommandGate(self.db, lambda c: asyncio.sleep(0, result=[]), clock=self.clock)
        surv = SurvivalPlanner(self.db, gate, clock=self.clock)
        cat = CatalogueManager(self.db, gate, surv, clock=self.clock)
        self.db.upsert_area(
            "Hobgoblin Keep",
            "LevelRange=1-5; Rec=1-5",
            rec_min_level=1,
            rec_max_level=5,
        )
        self.db.upsert_area(
            "Abandoned City of Calis",
            "LevelRange=20-30; Rec=20-30",
            rec_min_level=20,
            rec_max_level=30,
        )
        self.db.upsert_area_ladder(
            "Ashen Highlands",
            min_level=15,
            max_level=25,
            source="verified_test",
            verified=True,
        )
        # This test isolates level/cooldown filtering; leave location unset so
        # reachable-route filtering is covered by the dedicated test below.
        self.db.update_character_vitals(char_name="CatTester", room_key="", room_area="")
        cat.refresh_catalogue_coverage = lambda **kwargs: {
            "areas": [
                {"area": "Abandoned City of Calis", "kills_logged": 0, "mobs_with_drops_logged": 0, "items_known": 0, "mobs_known": 2},
                {"area": "Ashen Highlands", "kills_logged": 0, "mobs_with_drops_logged": 0, "items_known": 0, "mobs_known": 2},
                {"area": "Hobgoblin Keep", "kills_logged": 1, "mobs_with_drops_logged": 0, "items_known": 1, "mobs_known": 2},
                {"area": "Unrated Frontier", "kills_logged": 2, "mobs_with_drops_logged": 0, "items_known": 1, "mobs_known": 2},
            ]
        }

        selected = cat.get_lowest_coverage_areas(level=2, exclude_danger=True, limit=10)
        selected_names = {row["area"] for row in selected}
        self.assertNotIn("Abandoned City of Calis", selected_names)
        self.assertNotIn("Ashen Highlands", selected_names)
        self.assertIn("Hobgoblin Keep", selected_names)
        self.assertIn("Unrated Frontier", selected_names)
        gate._cooldowns["planner:unreachable_zone:unrated frontier"] = (1, self.clock() + 60.0)
        after_failure_cooldown = cat.get_lowest_coverage_areas(level=2, exclude_danger=True, limit=10)
        self.assertNotIn("Unrated Frontier", {row["area"] for row in after_failure_cooldown})



    def test_lowest_coverage_sweep_uses_reachable_cartobot_route(self) -> None:
        gate = CommandGate(self.db, lambda c: asyncio.sleep(0, result=[]), clock=self.clock)
        surv = SurvivalPlanner(self.db, gate, clock=self.clock)
        cat = CatalogueManager(self.db, gate, surv, clock=self.clock)
        start_key = self.db.upsert_room(100, "Start Room", "Hobgoblin Keep", visited=True)
        self.db.upsert_area("Hobgoblin Keep", "Rec=1-5", rec_min_level=1, rec_max_level=5)
        self.db.upsert_area("Connected Area", "Rec=1-5", rec_min_level=1, rec_max_level=5)
        self.db.upsert_area("Isolated Area", "Rec=1-5", rec_min_level=1, rec_max_level=5)
        self.db.update_character_vitals(
            char_name="Testi",
            class_name="Angel",
            level=2,
            room_key=start_key,
            room_vnum=100,
            room_title="Start Room",
            room_area="Hobgoblin Keep",
        )
        self.db.upsert_cartobot_room(vnum=100, name="Start Room", area="Hobgoblin Keep")
        self.db.upsert_cartobot_room(vnum=101, name="Connected Room", area="Connected Area")
        self.db.upsert_cartobot_room(vnum=200, name="Isolated Room", area="Isolated Area")
        self.db.upsert_cartobot_exit(from_vnum=100, direction="east", to_vnum=101)
        cat.refresh_catalogue_coverage = lambda **kwargs: {
            "areas": [
                {"area": "Connected Area", "kills_logged": 0, "mobs_with_drops_logged": 0, "items_known": 0, "mobs_known": 2},
                {"area": "Isolated Area", "kills_logged": 0, "mobs_with_drops_logged": 0, "items_known": 0, "mobs_known": 2},
            ]
        }

        selected = cat.get_lowest_coverage_areas(level=2, exclude_danger=True, limit=5)
        self.assertEqual([row["area"] for row in selected], ["Connected Area"])
        self.assertEqual(selected[0]["path"], [("east", "101::Connected Room::Connected Area")])
        self.assertTrue(selected[0]["uses_cartobot"])
        self.assertEqual(cat.get_lowest_coverage_areas(level=2, limit=0), [])


    def test_opportunistic_shop_scan_discovers_room_shop_once(self) -> None:
        room_key = self.db.upsert_room(
            2100, "Marsh Bank", "Sunken Fen", visited=True
        )
        self.db.update_character_vitals(room_key=room_key, room_vnum=2100)
        self.db.conn.execute(
            "UPDATE rooms SET mobs_seen_json = ? WHERE room_key = ?",
            ('["Theodore Dobbins is standing here."]', room_key),
        )
        self.db.conn.commit()
        sent: list[str] = []

        async def transport(command: str) -> list[str]:
            sent.append(command)
            if command == "list":
                return [
                    "[Lv Price] Item",
                    "[ 1 2 copper] a loaf of bread",
                ]
            return []

        gate = CommandGate(self.db, transport, clock=self.clock)
        cat = CatalogueManager(
            self.db, gate, SurvivalPlanner(self.db, gate, clock=self.clock), clock=self.clock
        )
        first = asyncio.run(cat.catalogue_current_room_shop(self.db.get_character_state()))
        second = asyncio.run(cat.catalogue_current_room_shop(self.db.get_character_state()))

        self.assertTrue(first["attempted"])
        self.assertEqual(first["count"], 1)
        self.assertFalse(second["attempted"])
        self.assertEqual(sent, ["list"])
        shop_rows = self.db.conn.execute(
            "SELECT shopkeeper FROM shops WHERE room_key = ?", (room_key,)
        ).fetchall()
        self.assertEqual(len(shop_rows), 1)
        self.assertIn("theodore dobbins", shop_rows[0]["shopkeeper"].lower())

    def test_opportunistic_nonshop_room_is_not_saved_as_a_shop(self) -> None:
        room_key = self.db.upsert_room(
            2100, "Marsh Bank", "Sunken Fen", visited=True
        )
        self.db.update_character_vitals(room_key=room_key, room_vnum=2100)
        self.db.conn.execute(
            "UPDATE rooms SET mobs_seen_json = ? WHERE room_key = ?",
            ('["A wandering bog rat is standing here."]', room_key),
        )
        self.db.conn.commit()
        sent: list[str] = []

        async def transport(command: str) -> list[str]:
            sent.append(command)
            if command == "list":
                return ["You do not see anything for sale."]
            return []

        gate = CommandGate(self.db, transport, clock=self.clock)
        cat = CatalogueManager(
            self.db, gate, SurvivalPlanner(self.db, gate, clock=self.clock), clock=self.clock
        )
        first = asyncio.run(cat.catalogue_current_room_shop(self.db.get_character_state()))
        second = asyncio.run(cat.catalogue_current_room_shop(self.db.get_character_state()))

        self.assertEqual(first["count"], 0)
        self.assertFalse(second["attempted"])
        self.assertEqual(sent, ["list"])
        self.assertEqual(
            self.db.conn.execute("SELECT COUNT(*) FROM shops").fetchone()[0], 0
        )

    def test_transient_shop_scan_failure_does_not_cache_room_as_nonshop(self) -> None:
        room_key = self.db.get_character_state()["room_key"]
        self.db.upsert_room(2100, "Marsh Bank", "Sunken Fen", visited=True)
        self.db.conn.execute(
            "UPDATE rooms SET mobs_seen_json = ? WHERE room_key = ?",
            ('["Theodore Dobbins is standing here."]', room_key),
        )
        self.db.conn.commit()
        gate = CommandGate(self.db, lambda command: asyncio.sleep(0, result=[]), clock=self.clock)
        cat = CatalogueManager(
            self.db, gate, SurvivalPlanner(self.db, gate, clock=self.clock), clock=self.clock
        )
        calls = 0

        async def flaky_catalogue_shop(shopkeeper: str, room_key: str | None = None):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise FailedActionError("temporary gate cooldown")
            return {"shop_key": 1, "count": 1, "outcome": "ok", "items": []}

        cat.catalogue_shop = flaky_catalogue_shop
        first = asyncio.run(cat.catalogue_current_room_shop(self.db.get_character_state()))
        state = self.db.get_kv("catalogue_shop_scan_state")
        self.assertFalse(first["attempted"])
        self.assertTrue(state[room_key]["retryable"])
        self.assertFalse(state[room_key]["is_shop"])

        state[room_key]["last_attempt"] = 0.0
        self.db.set_kv("catalogue_shop_scan_state", state)
        second = asyncio.run(cat.catalogue_current_room_shop(self.db.get_character_state()))
        self.assertTrue(second["attempted"])
        self.assertEqual(second["count"], 1)
        self.assertTrue(self.db.get_kv("catalogue_shop_scan_state")[room_key]["is_shop"])

    def test_bracket_shop_rows_with_stock_marker_are_catalogued(self) -> None:
        from dod_bot_pkg.catalogue import parse_shop_list_output

        parsed, unknown = parse_shop_list_output([
            "[Lv Price Qty] Item",
            "[10 100 ---] a healing potion",
        ])
        self.assertEqual(unknown, [])
        self.assertEqual(len(parsed), 1)
        self.assertEqual(parsed[0]["level"], 10)
        self.assertEqual(parsed[0]["price"], 100)
        self.assertEqual(parsed[0]["qty_text"], "---")
        self.assertEqual(parsed[0]["item_name"], "a healing potion")

    def test_known_shop_remains_refreshable_when_temporarily_out_of_stock(self) -> None:
        room_key = self.db.upsert_room(
            2100, "Marsh Bank", "Sunken Fen", visited=True
        )
        self.db.update_character_vitals(room_key=room_key, room_vnum=2100)
        self.db.conn.execute(
            "UPDATE rooms SET mobs_seen_json = ? WHERE room_key = ?",
            ('["Theodore Dobbins is standing here."]', room_key),
        )
        self.db.upsert_shop(
            shopkeeper="Theodore Dobbins",
            room_key=room_key,
            room_vnum=2100,
            area="Sunken Fen",
            raw_list_text="[Lv Price] Item",
        )
        self.db.conn.commit()
        sent: list[str] = []

        async def transport(command: str) -> list[str]:
            sent.append(command)
            return ["You do not see anything for sale."] if command == "list" else []

        gate = CommandGate(self.db, transport, clock=self.clock)
        cat = CatalogueManager(
            self.db, gate, SurvivalPlanner(self.db, gate, clock=self.clock), clock=self.clock
        )
        first = asyncio.run(cat.catalogue_current_room_shop(self.db.get_character_state()))
        second = asyncio.run(cat.catalogue_current_room_shop(self.db.get_character_state()))

        self.assertEqual(first["count"], 0)
        self.assertFalse(second["attempted"])
        self.assertTrue(self.db.get_kv("catalogue_shop_scan_state")[room_key]["is_shop"])
        self.assertEqual(sent, ["list"])

if __name__ == "__main__":
    unittest.main()
