import asyncio
import json
import tempfile
import unittest
from pathlib import Path

from dod_bot_pkg.catalogue import CatalogueManager
from dod_bot_pkg.command_gate import CommandGate
from dod_bot_pkg.db import BotDatabase
from dod_bot_pkg.survival import SurvivalPlanner
from dod_bot_pkg.supplies import SHOP_BUY_CONFIRM_RE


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

    def test_cartobot_bridge_discovers_shop_in_any_occupied_room(self) -> None:
        sent: list[str] = []

        async def transport(cmd: str) -> list[str]:
            sent.append(cmd)
            if cmd == "list":
                return [
                    "[Lv  Price] Item",
                    "[ 1    50 gold] ( 10) a slice of wayfarer's bread",
                ]
            return []

        room_key = self.db.upsert_room(2100, "Marsh Bank", "Sunken Fen", visited=True)
        self.db.update_character_vitals(room_key=room_key, room_vnum=2100, room_area="Sunken Fen")
        self.db.conn.execute(
            "UPDATE rooms SET mobs_seen_json = ? WHERE room_key = ?",
            (json.dumps(["Marcus the Armorer is standing here."]), room_key),
        )
        self.db.conn.commit()
        gate = CommandGate(self.db, transport, clock=self.clock)
        surv = SurvivalPlanner(self.db, gate, clock=self.clock)
        cat = CatalogueManager(self.db, gate, surv, clock=self.clock)

        result = asyncio.run(cat.probe_current_room_shop())
        self.assertTrue(result["attempted"])
        self.assertTrue(result["found"])
        self.assertEqual(result["shopkeeper"], "Marcus the Armorer")
        self.assertEqual(result["count"], 1)
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM shop_items").fetchone()[0], 1)

        second = asyncio.run(cat.probe_current_room_shop())
        self.assertFalse(second["attempted"])
        self.assertEqual(second["reason"], "probe_cooldown")
        self.assertEqual(sent.count("list"), 1)

    def test_shopkeeper_handover_is_valid_buy_confirmation(self) -> None:
        self.assertTrue(SHOP_BUY_CONFIRM_RE.search("The shopkeeper hands you a loaf of bread."))
        self.assertTrue(SHOP_BUY_CONFIRM_RE.search("The merchant gives you a healing scroll."))
        self.assertTrue(SHOP_BUY_CONFIRM_RE.search("You buy a loaf of bread."))
        self.assertFalse(SHOP_BUY_CONFIRM_RE.search("Ok."))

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


if __name__ == "__main__":
    unittest.main()
