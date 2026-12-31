import asyncio
import tempfile
import unittest
from pathlib import Path
from typing import Any

from dod_bot_pkg.bosses import BossEngine
from dod_bot_pkg.catalogue import CatalogueManager
from dod_bot_pkg.combat import CombatActionSpec, CombatEngine
from dod_bot_pkg.command_gate import CommandGate
from dod_bot_pkg.crawler import ESSENTIAL_HELP_TOPICS, MasterCrawler
from dod_bot_pkg.db import BotDatabase
from dod_bot_pkg.equipment import EquipmentManager
from dod_bot_pkg.login import LoginManager, LoginState
from dod_bot_pkg.orchestrator import BotOrchestrator
from dod_bot_pkg.planner import PlannedTask
from dod_bot_pkg.skills import SkillsManager
from dod_bot_pkg.supplies import SuppliesManager
from dod_bot_pkg.survival import SurvivalPlanner


class FakeClock:
    def __init__(self, t: float = 10000.0) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t

    def advance(self, sec: float) -> None:
        self.t += sec


class _DummyMapper:
    def __init__(self) -> None:
        self.calls: list[str] = []

    async def explore(self, max_steps: int = 1) -> int:
        self.calls.append(f"explore:{max_steps}")
        return 1

    async def step_move(self, direction: str, expected_to_key: str | None = None) -> tuple[bool, str | None]:
        self.calls.append(f"move:{direction}")
        return True, expected_to_key


class _DummyPlanner:
    def __init__(self, task: PlannedTask) -> None:
        self.task = task

    def next_task(self) -> PlannedTask:
        return self.task

    def plan_next_task(self, player_state: dict[str, Any]) -> PlannedTask:
        return self.task


class TestNestorBooksAndCommands(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = BotDatabase(Path(self.tmp.name) / "test.db")
        self.clock = FakeClock()
        self.room_key = self.db.upsert_room(1730, "Hilorex Temple", "Academy")
        self.db.update_character_vitals(
            char_name="Kael",
            race="Human",
            class_name="Warrior",
            level=8,
            hp_cur=200,
            hp_max=200,
            resource_type="m",
            resource_cur=0,
            resource_max=0,
            alignment=500,
            room_vnum=1730,
            room_title="Hilorex Temple",
            room_area="Academy",
            room_key=self.room_key,
            total_copper=0,
            gold=0,
        )

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def test_supplies_live_shop_offer_rejects_cached_stock_and_room_race(self) -> None:
        room_key = self.db.get_character_state().get("room_key")
        sent: list[str] = []

        async def transport(cmd: str) -> list[str]:
            sent.append(cmd)
            if cmd == "list":
                return ["5 copper an apple"]
            return []

        gate = CommandGate(self.db, transport, clock=self.clock)
        supplies = SuppliesManager(self.db, gate)
        offer = asyncio.run(supplies._verify_live_shop_offer(room_key, "apple"))
        self.assertEqual(offer, {"item_name": "an apple", "price": 5, "currency": "copper"})
        self.assertEqual(sent, ["list"])

        async def changing_transport(cmd: str) -> list[str]:
            if cmd == "list":
                self.db.update_character_vitals(room_key="different-room")
                return ["5 copper an apple"]
            return []

        gate2 = CommandGate(self.db, changing_transport, clock=self.clock)
        supplies2 = SuppliesManager(self.db, gate2)
        rejected = asyncio.run(supplies2._verify_live_shop_offer(room_key, "apple"))
        self.assertIsNone(rejected)

    def test_supplies_purchase_inventory_refresh_requires_authoritative_header(self) -> None:
        responses = {
            "inventory": ["You are carrying (1/20):", "a silver sword"],
        }
        gate = CommandGate(self.db, lambda cmd: asyncio.sleep(0, result=responses.get(cmd, [])), clock=self.clock)
        equipment = EquipmentManager(self.db, gate)
        supplies = SuppliesManager(self.db, gate, equipment=equipment)
        items = asyncio.run(supplies._refresh_live_inventory_for_purchase())
        self.assertIsNotNone(items)
        assert items is not None
        self.assertEqual(supplies._inventory_item_count(items, "the silver sword"), 1)
        gate2 = CommandGate(self.db, lambda cmd: asyncio.sleep(0, result=["Ok."]), clock=self.clock)
        supplies2 = SuppliesManager(self.db, gate2, equipment=EquipmentManager(self.db, gate2))
        self.assertIsNone(asyncio.run(supplies2._refresh_live_inventory_for_purchase()))

    def test_purchase_wallet_refresh_replaces_stale_balance_and_fails_closed(self) -> None:
        self.db.update_character_vitals(gold=99, total_copper=9900)
        self.db.set_kv("currency_breakdown", {"gold": 99, "total_copper": 9900})
        gate = CommandGate(self.db, lambda cmd: asyncio.sleep(0, result=["Gold: 0"] if cmd == "score" else []), clock=self.clock)
        supplies = SuppliesManager(self.db, gate)
        wallet = asyncio.run(supplies._refresh_live_wallet_for_purchase())
        self.assertEqual(wallet, 0)
        self.assertFalse(supplies.can_afford(1, "copper"))
        gate2 = CommandGate(self.db, lambda cmd: asyncio.sleep(0, result=["You are in a room."]), clock=self.clock)
        supplies2 = SuppliesManager(self.db, gate2)
        self.assertIsNone(asyncio.run(supplies2._refresh_live_wallet_for_purchase()))

    def test_score_currency_formats_replace_stale_balances_and_breakdown(self) -> None:
        gate = CommandGate(self.db, lambda cmd: asyncio.sleep(0, result=[]), clock=self.clock)
        supplies = SuppliesManager(self.db, gate)
        self.db.set_kv("currency_breakdown", {"gold": 99, "total_copper": 9900})
        self.db.update_character_vitals(gold=99, total_copper=9900)
        supplies.parse_score_stats(["Gold: 7"])
        state = self.db.get_character_state()
        self.assertEqual(state.get("gold"), 7)
        self.assertEqual(state.get("total_copper"), 700)
        self.assertEqual(self.db.get_kv("currency_breakdown")["source"], "gold_only")

        self.db.set_kv("currency_breakdown", {"gold": 99, "total_copper": 9900})
        supplies.parse_score_stats(["Total Copper: 43"])
        state = self.db.get_character_state()
        self.assertEqual(state.get("gold"), 0)
        self.assertEqual(state.get("total_copper"), 43)
        self.assertEqual(self.db.get_kv("currency_breakdown"), {"source": "total_copper", "total_copper": 43})

        supplies.parse_score_stats(["Gold: 0"])
        survival = SurvivalPlanner(self.db, gate, supplies=supplies, clock=self.clock)
        self.assertFalse(survival._has_hilorex_copper_or_unobserved())

        supplies.parse_score_stats(["Platinum: 1", "Gold: 2", "Silver: 3", "Copper: 4"])
        state = self.db.get_character_state()
        self.assertEqual(state.get("total_copper"), 734)
        self.assertEqual(self.db.get_kv("currency_breakdown")["total_copper"], 734)

    def test_command_registry_essential_topics_and_immortal_refusal_no_loop(self) -> None:
        for req in ("read", "recite", "drop", "where", "affects", "pcolors", "immprompt"):
            self.assertIn(req, ESSENTIAL_HELP_TOPICS)

        sent: list[str] = []

        async def transport(cmd: str) -> list[str]:
            sent.append(cmd)
            if cmd == "commands":
                return [
                    "--- General Commands ---",
                    "look       score      where      affects",
                    "read       recite     drop       pcolors    quaff",
                    "(51) immprompt",
                ]
            if cmd == "hlist 0 100":
                return ["0 LOOK", "0 READ"]
            if cmd == "help LOOK":
                return ["LOOK lets you inspect your surroundings."]
            if cmd == "help READ":
                return ["Syntax: read <book|board>", "Reads a book or note."]
            if cmd == "help RECITE":
                return ["Syntax: recite <scroll> [target]", "Recites a magical scroll."]
            if cmd == "help DROP":
                return ["Syntax: drop <item>", "Drops an object onto the floor."]
            if cmd == "help WHERE":
                return ["Syntax: where", "Shows nearby players in the area."]
            if cmd == "help AFFECTS":
                return ["Syntax: affects", "Displays active spells affecting you."]
            if cmd == "help PCOLORS":
                return ["Syntax: pcolors", "Configure prompt color codes."]
            low_c = cmd.lower()
            if low_c == "help immprompt":
                return ["No help on 'immprompt' — immortal only."]
            if low_c == "help score":
                return ["SCORE displays your character statistics."]
            if low_c == "help quaff":
                return ["Syntax: quaff <potion>", "Drinks a potion."]
            if low_c == "help class":
                return ["0 Mage  3 Warrior"]
            if cmd == "slist Warrior":
                return ["Skill 1: rescue (50%)"]
            if cmd == "areas":
                return ["{ 1 10} Roysten Academy"]
            if cmd in ("deities", "quests", "clans"):
                return ["None listed"]
            return [f"Valid help for {cmd}."]

        gate = CommandGate(self.db, transport, clock=self.clock)
        crawler = MasterCrawler(self.db, gate, is_stopped=lambda: False)

        summary = asyncio.run(crawler.run_essential_crawl())
        self.assertGreaterEqual(summary["command_registry"], 10)

        reg = {r["command_name"]: r for r in self.db.get_command_registry()}
        self.assertIn("where", reg)
        self.assertIn("pcolors", reg)
        self.assertIn("immprompt", reg)
        self.assertEqual(reg["immprompt"]["min_level"], 51)
        self.assertEqual(reg["immprompt"]["help_verified"], 0)
        self.assertEqual(reg["where"]["help_verified"], 1)

        # Drain queued commands via run_remaining_crawl; immprompt must NOT infinite-loop
        asyncio.run(crawler.run_remaining_crawl())
        self.assertEqual(sum(1 for c in sent if c.lower() == "help immprompt"), 1)

        reg_after = {r["command_name"]: r for r in self.db.get_command_registry()}
        self.assertEqual(reg_after["score"]["help_verified"], 1)
        self.assertEqual(reg_after["quaff"]["help_verified"], 1)
        self.assertEqual(reg_after["immprompt"]["help_verified"], 0)

        # Subsequent calls do NOT retry refused immprompt or already-crawled commands
        before_sent = len(sent)
        step2 = asyncio.run(crawler.crawl_remaining_step(max_items=10))
        self.assertEqual(step2["advanced"], 0)
        self.assertEqual(sum(1 for c in sent if c.lower() == "help immprompt"), 1)
        self.assertEqual(len(sent), before_sent)

    def test_nestor_books_unverified_until_verified_total_copper_and_use(self) -> None:
        sent: list[str] = []
        nestor_room = self.db.upsert_room(1750, "Nestor's Shop", "Academy")
        self.db.update_character_vitals(
            room_key=nestor_room,
            room_vnum=1750,
            room_title="Nestor's Shop",
            total_copper=25000,  # 250 gold worth of copper, while gold=0!
            gold=0,
        )

        async def transport(cmd: str) -> list[str]:
            sent.append(cmd)
            if cmd == "help read":
                return ["Syntax: read <book> [target]", "Allows any class to read magical books."]
            if cmd == "help recite":
                return ["Syntax: recite <scroll> [target]"]
            if cmd == "help quaff":
                return ["Syntax: quaff <potion>"]
            if cmd == "help drop":
                return ["Syntax: drop <item>"]
            if cmd == "list":
                return [
                    "[Lv  Price] Item",
                    "[ 1   150 gold] Book of Lands",
                    "[ 1    75 gold] Book of Recall (Hilorex)",
                ]
            if cmd == "examine lands":
                return ["It is the Book of Lands. Read it on an item to identify it."]
            if cmd == "examine book":
                return [
                    "It is a Book of Recall (Hilorex).",
                    "To use it, read the book and drop it afterward when spent.",
                ]
            if cmd == "read lands sword":
                return [
                    "Object 'an enchanted longsword' is weapon.",
                    "Special properties: magic",
                    "Its weight is 7, value is 450, and level is 6.",
                    "Damage is 8 to 14 (average 11).",
                    "Affects hitroll by 2.",
                    "Affects damroll by 3.",
                ]
            if cmd == "read book":
                return ["You read the Book of Recall and vanish back to Hilorex!"]
            if cmd == "drop book":
                return ["You drop Book of Recall (Hilorex)."]
            return []

        gate = CommandGate(self.db, transport, clock=self.clock)
        surv = SurvivalPlanner(self.db, gate, clock=self.clock)
        sup = SuppliesManager(self.db, gate, auto_seed=True)

        # 1. Seeded unverified -> never usable before live verification!
        seeded = {r["item_key"]: r for r in self.db.get_all_consumables(include_empty=True)}
        self.assertIn("book_of_lands_identify", seeded)
        self.assertIn("nestor_recall_book", seeded)
        self.assertEqual(seeded["book_of_lands_identify"]["needs_verification"], 1)
        self.assertEqual(seeded["nestor_recall_book"]["needs_verification"], 1)
        self.assertEqual(seeded["book_of_lands_identify"]["order_only"], 0)
        self.assertIsNone(sup.has_verified_identify_book())
        self.assertIsNone(sup.has_verified_recall_book())

        unver_id = asyncio.run(sup.use_identify_book("sword"))
        unver_rec = asyncio.run(sup.use_recall_book())
        self.assertFalse(unver_id["used"])
        self.assertFalse(unver_rec["used"])
        self.assertEqual(sent, [])

        # 2. Live verification via `list` + `help read/recite/drop` + `examine`
        ver = asyncio.run(sup.verify_shop_consumables("Nestor", room_key=nestor_room))
        self.assertTrue(ver["ok"])
        self.assertIn("book_of_lands_identify", ver["verified"])
        self.assertIn("nestor_recall_book", ver["verified"])

        # Affordability uses total_copper cleanly (25000 copper == 250 gold >= 150 gold)
        self.assertEqual(sup.effective_funds(), (250, 25000))
        self.assertTrue(sup.can_afford(150, "gold"))
        self.assertFalse(sup.can_afford(300, "gold"))
        shop_k = self.db.upsert_shop("Nestor", nestor_room, 1750, "Academy", "[ 1 150 gold] Book of Lands")
        self.db.upsert_shop_item(shop_k, "Book of Lands", 150, "gold", 1, "unlimited", "[ 1 150 gold] Book of Lands")
        plan = sup.plan_book_of_the_lands_purchase()
        self.assertTrue(plan["ready"])

        # Grant 2 copies of each book to inventory and test execution + drop semantics
        self.db.upsert_consumable(
            item_key="book_of_lands_identify",
            item_name="Book of Lands",
            keyword="lands",
            item_type="scroll",
            kind="book",
            role="identify",
            count=2,
            identified=True,
            needs_verification=False,
            use_verb="read",
            requires_drop=False,
        )
        self.db.upsert_consumable(
            item_key="nestor_recall_book",
            item_name="Book of Recall (Hilorex)",
            keyword="book",
            item_type="scroll",
            kind="book",
            role="recall",
            count=2,
            identified=True,
            needs_verification=False,
            use_verb="read",
            requires_drop=True,
        )

        self.assertIsNotNone(sup.has_verified_identify_book())
        self.assertIsNotNone(sup.has_verified_recall_book())

        # Identify book uses `read lands sword` WITHOUT dropping
        id_res = asyncio.run(sup.use_identify_book("sword"))
        self.assertTrue(id_res["used"])
        self.assertEqual(id_res["command"], "read lands sword")
        self.assertFalse(id_res["dropped"])
        self.assertNotIn("drop lands", sent)
        self.assertEqual(id_res["remaining_count"], 1)

        # Recall book uses `read book` AND executes `drop book` because requires_drop=True was verified
        rec_res = asyncio.run(sup.use_recall_book())
        self.assertTrue(rec_res["used"])
        self.assertEqual(rec_res["command"], "read book")
        self.assertTrue(rec_res["dropped"])
        self.assertIn("drop book", sent)
        self.assertEqual(rec_res["remaining_count"], 1)

    def test_warrior_post_kill_identify_with_book_and_auto_equip_in_orchestrator(self) -> None:
        sent: list[str] = []

        async def transport(cmd: str) -> list[str]:
            sent.append(cmd)
            if cmd == "kill orc":
                return [
                    "Your slash decimates an orc warrior!",
                    "an orc warrior is DEAD!!",
                    "You receive 320 experience points.",
                    "You get a scarred iron vambrace from the corpse of an orc warrior.",
                ]
            if cmd == "read lands vambrace":
                return [
                    "Object 'a scarred iron vambrace' is armor.",
                    "Special properties: magic",
                    "Its weight is 4, value is 400, and level is 5.",
                    "Wear locations: arms",
                    "Armor class is 12.",
                    "Affects damroll by 3.",
                    "Affects hitroll by 2.",
                ]
            if cmd == "wear vambrace":
                return ["You wear a scarred iron vambrace on your arms."]
            return []

        gate = CommandGate(self.db, transport, clock=self.clock)
        surv = SurvivalPlanner(self.db, gate, clock=self.clock)
        cat = CatalogueManager(self.db, gate, surv, clock=self.clock)
        eq = EquipmentManager(self.db, gate, surv, catalogue=cat)
        sup = SuppliesManager(self.db, gate, equipment=eq)
        cat.supplies = sup
        surv.supplies = sup

        self.db.upsert_consumable(
            item_key="book_of_lands_identify",
            item_name="Book of Lands",
            keyword="lands",
            item_type="scroll",
            kind="book",
            role="identify",
            count=2,
            identified=True,
            needs_verification=False,
            use_verb="read",
            requires_drop=False,
        )
        self.db.upsert_help_topic(
            primary_keyword="READ",
            min_level=0,
            aliases=["READ"],
            keywords_raw="READ",
            body_raw_ansi="Syntax: read <book>",
            body_plain="Syntax: read <book>",
        )

        # Direct CatalogueManager check for Warrior (no identify spell)
        self.assertTrue(cat.is_identify_capable())

        combat = CombatEngine(self.db, gate, surv, cat, clock=self.clock, supplies=sup)
        skills = SkillsManager(self.db, gate, surv)
        login = LoginManager(
            self.db,
            gate,
            session_provider=lambda: None,
            initially_logged_in=True,
        )
        login.state = LoginState.LOGGED_IN
        planner = _DummyPlanner(
            PlannedTask(task_type="hunting", category="hunting", reason="hunt orc", target="orc")
        )
        orch = BotOrchestrator(
            db=self.db,
            gate=gate,
            planner=planner,  # type: ignore[arg-type]
            survival=surv,
            combat=combat,
            skills=skills,
            equipment=eq,
            mapper=_DummyMapper(),  # type: ignore[arg-type]
            catalogue=cat,
            login=login,
            clock=self.clock,
        )
        orch.start("#botstart")
        step_res = asyncio.run(orch.step_once())
        self.assertTrue(step_res["executed"])
        self.assertIn("read lands vambrace", sent)
        self.assertIn("wear vambrace", sent)

        equipped = {g["slot"]: g for g in self.db.get_equipped_gear()}
        self.assertIn("arms", equipped)
        self.assertEqual(equipped["arms"]["item_name"], "a scarred iron vambrace")
        self.assertEqual(len(step_res["outcome"].get("post_kill_loot") or []), 1)
        self.assertTrue(step_res["outcome"]["post_kill_loot"][0]["equip"]["equipped"])

    def test_dual_slot_equip_antigood_and_zap_recovery(self) -> None:
        sent: list[str] = []

        async def transport(cmd: str) -> list[str]:
            sent.append(cmd)
            if cmd == "wear silver":
                return ["You slide a silver band on your finger."]
            if cmd == "wear bronze":
                return ["You slide a bronze ring on your finger."]
            if cmd == "remove bronze":
                return ["You stop using a bronze ring."]
            if cmd == "wear gold":
                return ["You slide a gold signet on your finger."]
            if cmd == "wear cursedband":
                return ["You are zapped by a wicked crimson ring and drop it."]
            if cmd == "wear silver":
                return ["You slide a silver band on your finger."]
            return []

        gate = CommandGate(self.db, transport, clock=self.clock)
        surv = SurvivalPlanner(self.db, gate, clock=self.clock)
        eq = EquipmentManager(self.db, gate, surv)

        k_silver = self.db.upsert_item(
            name="a silver band",
            keywords="silver band",
            item_type="armor",
            wear_location="finger",
            level=4,
            stats=[("Armor class", "4"), ("Affects hitroll", "2")],
        )
        k_bronze = self.db.upsert_item(
            name="a bronze ring",
            keywords="bronze ring",
            item_type="armor",
            wear_location="finger",
            level=3,
            stats=[("Armor class", "2")],
        )
        k_gold = self.db.upsert_item(
            name="a gold signet",
            keywords="gold signet",
            item_type="armor",
            wear_location="finger",
            level=6,
            stats=[("Armor class", "8"), ("Affects damroll", "4")],
        )
        k_antigood = self.db.upsert_item(
            name="an evil iron ring",
            keywords="evil ring",
            item_type="armor",
            wear_location="finger",
            special_properties="antigood",
            level=5,
            stats=[("Affects damroll", "6")],
        )
        k_zap = self.db.upsert_item(
            name="a wicked crimson ring",
            keywords="cursedband",
            item_type="armor",
            wear_location="finger",
            special_properties="magic",
            level=6,
            stats=[("Affects damroll", "10")],
        )

        # 1. Fill slot 1 (`finger`)
        r1 = asyncio.run(eq.equip_if_upgrade("silver", k_silver))
        self.assertTrue(r1["equipped"])
        self.assertEqual(r1["slot"], "finger")

        # 2. Fill slot 2 (`finger_2`) WITHOUT removing slot 1!
        r2 = asyncio.run(eq.equip_if_upgrade("bronze", k_bronze))
        self.assertTrue(r2["equipped"])
        self.assertEqual(r2["slot"], "finger_2")
        self.assertNotIn("remove silver", sent)

        # Wishlist sees `gold signet` as upgrade over weaker slot (`bronze`)
        wl = eq.build_gear_wishlist()
        self.assertTrue(any(w["item_name"] == "a gold signet" for w in wl))

        # 3. Both slots filled -> upgrade weaker slot (`bronze` in `finger_2`), keeping `silver` in `finger`!
        r3 = asyncio.run(eq.equip_if_upgrade("gold", k_gold))
        self.assertTrue(r3["equipped"])
        self.assertEqual(r3["slot"], "finger_2")
        self.assertEqual(r3["replaced"], "a bronze ring")
        self.assertIn("remove bronze", sent)
        gear_map = {g["slot"]: g for g in self.db.get_equipped_gear()}
        self.assertEqual(gear_map["finger"]["item_name"], "a silver band")
        self.assertEqual(gear_map["finger_2"]["item_name"], "a gold signet")

        # 4. Hyphenless `antigood` refused cleanly for +500 alignment character
        ev_ag = eq.score_item(k_antigood)
        self.assertFalse(ev_ag.usable)
        self.assertIn("anti-good", ev_ag.refusal_reason or "")

        # 5. Zap failure removes weaker (`silver`), fails on zap, restores `silver`, and never retries `k_zap`
        sent.clear()
        # Mock remove silver response
        async def transport_zap(cmd: str) -> list[str]:
            sent.append(cmd)
            if cmd == "remove silver":
                return ["You stop using a silver band."]
            if cmd == "wear cursedband":
                return ["You are zapped by a wicked crimson ring and drop it."]
            if cmd == "wear silver":
                return ["You slide a silver band on your finger."]
            return []

        gate2 = CommandGate(self.db, transport_zap, clock=self.clock)
        surv2 = SurvivalPlanner(self.db, gate2, clock=self.clock)
        eq2 = EquipmentManager(self.db, gate2, surv2)
        r4 = asyncio.run(eq2.equip_if_upgrade("cursedband", k_zap))
        self.assertFalse(r4["equipped"])
        self.assertTrue(r4.get("restricted"))
        self.assertIn("wear silver", sent)

        # Subsequent attempt must skip immediately from DB flag without touching transport
        before = len(sent)
        r5 = asyncio.run(eq2.equip_if_upgrade("cursedband", k_zap))
        self.assertFalse(r5["equipped"])
        self.assertEqual(len(sent), before)

    def test_unsafe_flee_falls_back_to_nestor_recall_book_when_recall_fails(self) -> None:
        r_yigos = self.db.upsert_room(1734, "Yigos's Sanctum", "Hobgoblin Keep")
        r_ankheg = self.db.upsert_room(1735, "Dark Pit", "Hobgoblin Keep")
        self.db.upsert_room_exit(r_yigos, "east", to_room_key=r_ankheg)
        self.db.flag_room_aggro_on_entry(r_ankheg, "Ankheg", mob_level=17)
        self.db.upsert_help_topic(
            primary_keyword="FLEE",
            min_level=0,
            aliases=["FLEE"],
            keywords_raw="FLEE",
            body_raw_ansi="FLEE sends you in a random direction out of combat.",
            body_plain="FLEE sends you in a random direction out of combat.",
        )
        self.db.upsert_help_topic(
            primary_keyword="WIMPY",
            min_level=0,
            aliases=["WIMPY"],
            keywords_raw="WIMPY",
            body_raw_ansi="WIMPY sets automatic flee.",
            body_plain="WIMPY sets automatic flee.",
        )
        self.db.upsert_help_topic(
            primary_keyword="READ",
            min_level=0,
            aliases=["READ"],
            keywords_raw="READ",
            body_raw_ansi="Syntax: read <book>",
            body_plain="Syntax: read <book>",
        )
        self.db.upsert_help_topic(
            primary_keyword="DROP",
            min_level=0,
            aliases=["DROP"],
            keywords_raw="DROP",
            body_raw_ansi="Syntax: drop <item>",
            body_plain="Syntax: drop <item>",
        )
        self.db.update_character_vitals(
            room_key=r_yigos,
            room_vnum=1734,
            hp_cur=15,
            hp_max=100,
            in_combat=1,
        )

        sent: list[str] = []

        async def transport(cmd: str) -> list[str]:
            sent.append(cmd)
            if cmd == "recall":
                return ["You failed!"]
            if cmd == "read book":
                return ["You read the Book of Recall and vanish back to Hilorex!"]
            if cmd == "drop book":
                return ["You drop Book of Recall (Hilorex)."]
            return []

        gate = CommandGate(self.db, transport, clock=self.clock)
        surv = SurvivalPlanner(self.db, gate, clock=self.clock)
        sup = SuppliesManager(self.db, gate)
        surv.supplies = sup
        self.db.upsert_consumable(
            item_key="nestor_recall_book",
            item_name="Book of Recall (Hilorex)",
            keyword="book",
            item_type="scroll",
            kind="book",
            role="recall",
            count=1,
            identified=True,
            needs_verification=False,
            use_verb="read",
            requires_drop=True,
        )

        cat = CatalogueManager(self.db, gate, surv, clock=self.clock, supplies=sup)
        bosses = BossEngine(self.db, gate, surv, supplies=sup)
        combat = CombatEngine(self.db, gate, surv, cat, bosses=bosses, supplies=sup, clock=self.clock)
        combat._ensure_fight("Yigos", "yigos")

        res = asyncio.run(combat.run_combat_step("yigos", [CombatActionSpec("kill {target}", "kill")]))
        self.assertNotIn("flee", sent)
        self.assertIn("recall", sent)
        self.assertIn("read book", sent)
        self.assertIn("drop book", sent)
        self.assertEqual(res["action"], "read book")
        self.assertEqual(res["outcome"], "recalled_instead_of_flee")
        self.assertEqual(res["method"], "recall_book")


if __name__ == "__main__":
    unittest.main()
