import asyncio
import tempfile
import unittest
from pathlib import Path

from dod_bot_pkg.bosses import BossEngine
from dod_bot_pkg.cartobot_importer import import_cartobot_bundle, query_imported_cartobot_knowledge
from dod_bot_pkg.catalogue import CatalogueManager
from dod_bot_pkg.character_creation import CLASS_PROFILES
from dod_bot_pkg.combat import CombatActionSpec, CombatEngine
from dod_bot_pkg.command_gate import CommandGate
from dod_bot_pkg.crawler import MasterCrawler
from dod_bot_pkg.db import BotDatabase
from dod_bot_pkg.equipment import EquipmentManager
from dod_bot_pkg.hunting import HuntingManager
from dod_bot_pkg.area_readiness import AreaReadinessManager
from dod_bot_pkg.ladder import AreaLadderManager, plan_coin_conversion
from dod_bot_pkg.learning import LearningEngine
from dod_bot_pkg.mapper import WorldMapper
from dod_bot_pkg.mudlet_map import MudletMapBuilder
from dod_bot_pkg.orchestrator import BotOrchestrator
from dod_bot_pkg.parser import StreamParser, parse_slist_block
from dod_bot_pkg.planner import PlannedTask, TaskPlanner
from dod_bot_pkg.quest_catalog import QuestCatalogManager
from dod_bot_pkg.quests import QuestManager
from dod_bot_pkg.skills import CLASS_TRAIN_PRIORITY, NO_PRACTICE, SkillsManager
from dod_bot_pkg.supervisor import ActivePlaySupervisor
from dod_bot_pkg.supplies import SuppliesManager, execute_buy_exact, normalize_currency_to_copper
from dod_bot_pkg.survival import SLEEP_HAZARD_RE, FOOD_SPEND, SurvivalPlanner


class FakeClock:
    def __init__(self, t: float = 1_750_000_000.0) -> None:
        self.t = float(t)

    def __call__(self) -> float:
        return self.t

    def advance(self, sec: float) -> None:
        self.t += float(sec)


class TestMasterReconciliationRegressions(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.clock = FakeClock()
        self.db_path = Path(self.tmp.name) / "master_reg.db"
        self.db = BotDatabase(self.db_path)

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def test_step1_currency_copper_standard_and_prime_stats(self) -> None:
        self.assertEqual(normalize_currency_to_copper(1, "platinum"), 500)
        self.assertEqual(normalize_currency_to_copper(1, "gold"), 100)
        self.assertEqual(normalize_currency_to_copper(1, "electrum"), 50)
        self.assertEqual(normalize_currency_to_copper(1, "silver"), 10)
        self.assertEqual(normalize_currency_to_copper(1, "copper"), 1)

        plan = plan_coin_conversion(platinum=1, gold=110, silver=0, copper=0, gold_to_platinum_threshold=100)
        self.assertTrue(plan["conserves_value"])
        self.assertEqual(plan["total_copper"], 1 * 500 + 110 * 100)
        self.assertEqual(plan["after"]["platinum"], 3)
        self.assertEqual(plan["after"]["gold"], 100)

        self.assertEqual(CLASS_TRAIN_PRIORITY["angel"][0], "wis")
        self.assertEqual(CLASS_TRAIN_PRIORITY["augurer"][0], "wis")
        self.assertEqual(CLASS_TRAIN_PRIORITY["demon"][0], "wis")
        self.assertEqual(CLASS_TRAIN_PRIORITY["psionicist"][0], "con")
        self.assertEqual(CLASS_TRAIN_PRIORITY["vampire"][0], "dex")
        self.assertEqual(CLASS_PROFILES["Vampire"]["prime_stats"][0], "dexterity")
        self.assertEqual(CLASS_PROFILES["Augurer"]["prime_stats"][0], "wisdom")
        self.assertEqual(CLASS_PROFILES["Psionicist"]["prime_stats"][0], "constitution")

    def test_step2_slist_class_isolation_minpos_style_and_no_practice(self) -> None:
        slist_lines = [
            "Level 1:",
            "  Spell: armor                  Current: 0%   Max: 95%  MinPos: fighting (evasive)",
            "  Skill: kick                   Current: 40%  Max: 85%  MinPos: fighting (aggressive)",
            "  Tongue: common                Current: 100% Max: 100%",
            "Level 5:",
            "  skill : mount                 Current: 75%  Max: 85%  MinPos: standing",
        ]
        entries, unknown = parse_slist_block("Warrior", slist_lines)
        by_name = {e["name"].lower(): e for e in entries}
        self.assertIn("armor", by_name)
        self.assertEqual(by_name["armor"]["min_pos"], "fighting")
        self.assertEqual(by_name["armor"]["required_style"], "evasive")
        self.assertEqual(by_name["kick"]["required_style"], "aggressive")
        self.assertEqual(by_name["mount"]["current_pct"], 75)
        self.assertEqual(by_name["mount"]["adept_pct"], 85)
        self.assertEqual(unknown, [])

        # `slist <class>` does NOT contaminate character_skills, whereas bare `slist` updates character_skills
        self.db.update_character_vitals(
            char_name="Kaelen",
            class_name="Warrior",
            level=10,
            position="resting",
            combat_style="standard",
        )
        sent: list[str] = []

        async def transport(cmd: str) -> list[str]:
            sent.append(cmd)
            if cmd == "slist warrior":
                return [
                    "Level 1:  Skill: kick                   Max: 85%",
                    "Level 1:  Tongue: common                Max: 100%",
                ]
            if cmd == "slist":
                return slist_lines
            return ["Ok."]

        gate = CommandGate(self.db, transport, clock=self.clock)
        surv = SurvivalPlanner(self.db, gate, clock=self.clock, wall_clock=self.clock)
        skills = SkillsManager(self.db, gate, surv)

        sync_res = asyncio.run(skills.sync_slist_for_character(class_name="Warrior", force=True))
        self.assertTrue(sync_res["synced"])
        self.assertIn("common", NO_PRACTICE)
        # NO_PRACTICE excluded from trainable list
        untrained = [s["name"].lower() for s in skills.get_untrained_unlocked_skills()]
        self.assertIn("kick", untrained)
        self.assertNotIn("common", untrained)

        # Bare slist records MinPos & Style on character_skills
        char_sync = asyncio.run(skills.sync_character_slist(force=True))
        self.assertTrue(char_sync["synced"])
        mount_rec = self.db.get_character_skill_record("Kaelen", "Warrior", "mount")
        self.assertIsNotNone(mount_rec)
        assert mount_rec is not None
        self.assertEqual(mount_rec["min_pos"], "standing")

        # CombatEngine enforces MinPos and required_style
        self.db.update_character_vitals(position="resting", in_combat=1)
        combat = CombatEngine(self.db, gate, surv, clock=self.clock)
        combat._ensure_fight("goblin", "goblin")
        armor_spec = CombatActionSpec(
            command_template="cast 'armor'",
            cooldown_key="combat:armor",
            skill_name="armor",
            min_pos="fighting",
            required_style="evasive",
        )
        kill_spec = CombatActionSpec(command_template="kill {target}", cooldown_key="combat:kill")
        step_res = asyncio.run(combat.run_combat_step("goblin", [armor_spec, kill_spec]))
        self.assertEqual(step_res["action"], "kill goblin")
        self.assertNotIn("cast 'armor'", sent)

    def test_step3_consumable_safety_scroll_int_food_and_wet_room(self) -> None:
        self.assertEqual(FOOD_SPEND, 12)
        self.db.update_character_vitals(
            char_name="Merlin",
            class_name="Mage",
            level=10,
            intelligence=22,
            total_copper=500,
        )

        async def noop_transport(cmd: str) -> list[str]:
            if cmd == "list":
                return [
                    "[ 1 25 copper ] a fresh trout",
                    "[ 1  8 copper ] a crusty bread",
                ]
            if cmd == "buy 'crusty bread'":
                return ["You buy a crusty bread for 8 copper."]
            if cmd == "eat bread":
                return ["You eat a crusty bread. You are full."]
            if cmd.startswith("look") or cmd == "north":
                return ["Dry Corridor", "Solid stone floor.", "[Exits: south]"]
            return ["Ok."]

        gate = CommandGate(self.db, noop_transport, clock=self.clock)
        sup = SuppliesManager(self.db, gate, clock=self.clock)

        fatal = sup.classify_consumable_safety({"item_key": "pot_martyr", "item_name": "Blood of the Martyr", "identified": True})
        self.assertEqual(fatal["safety_status"], "known_fatal")
        self.assertFalse(fatal["usable"])

        conflict = sup.classify_consumable_safety(
            {"item_key": "pot_weird", "item_name": "potion", "effect_text": "cure light and poison", "identified": True}
        )
        self.assertEqual(conflict["safety_status"], "conflicting")
        self.assertFalse(conflict["usable"])

        unk = sup.classify_consumable_safety({"item_key": "pot_unk", "item_name": "vial", "identified": False})
        self.assertEqual(unk["safety_status"], "unknown")
        self.assertFalse(unk["usable"])

        # Permanent rejection blocklist
        sup.record_consumable_failure("pot_bad", reason="Wrong alignment!")
        blocked, _ = sup.is_consumable_blocked("pot_bad")
        self.assertTrue(blocked)

        # Scroll INT gate thresholds (70-80->23, 80-90->24, 90-100->25)
        self.assertFalse(sup.can_recite_scroll("scr_75", item_level=75, intelligence=22)[0])
        self.assertTrue(sup.can_recite_scroll("scr_75", item_level=75, intelligence=23)[0])
        self.assertFalse(sup.can_recite_scroll("scr_85", item_level=85, intelligence=23)[0])
        self.assertTrue(sup.can_recite_scroll("scr_85", item_level=85, intelligence=24)[0])
        self.assertFalse(sup.can_recite_scroll("scr_95", item_level=95, intelligence=24)[0])
        self.assertTrue(sup.can_recite_scroll("scr_95", item_level=95, intelligence=25)[0])

        # FLOOR_FOOD excludes NPC speech/presence lines
        self.db.upsert_food_item("crusty bread", "bread", "test")
        self.db.upsert_food_item("apple", "apple", "test")
        surv = SurvivalPlanner(self.db, gate, clock=self.clock, supplies=sup, wall_clock=self.clock)
        matches = surv.match_foods_in_lines(
            [
                "The baker says, 'Fresh apple pie here!'",
                "A plump apple sits on the ground.",
            ]
        )
        self.assertEqual([m["eat_keyword"] for m in matches], ["apple"])

        # WET_ROOM detection
        self.assertTrue(surv.is_wet_room(room_lines=["An Underground Lake", "Deep dark water."]))

        # execute_buy_exact quotes multi-word items
        cmds: list[str] = []

        async def buy_t(cmd: str) -> list[str]:
            cmds.append(cmd)
            if cmd == "buy 'cheese wheel'":
                return ["You buy a cheese wheel."]
            return ["Huh?"]

        g_buy = CommandGate(self.db, buy_t, clock=self.clock)
        bres, cmd_used, _ = asyncio.run(execute_buy_exact(g_buy, "a cheese wheel", "cheese", cooldown_key="test:buy"))
        self.assertEqual(cmd_used, "buy 'cheese wheel'")
        self.assertEqual(bres.outcome, "ok")

    def test_step4_equipment_weapon_skill_joint_hands_worth_and_merchant_guards(self) -> None:
        self.db.update_character_vitals(
            char_name="Arthas",
            class_name="Warrior",
            level=25,
            alignment=500,
            charisma=14,
            total_copper=2000,
            hitroll=10,
            damroll=10,
        )
        self.db.upsert_skill("Warrior", "Skill", 1, "swords", 95)
        self.db.upsert_character_skill(
            char_name="Arthas",
            class_name="Warrior",
            skill_type="Skill",
            skill_name="swords",
            unlocked_level=1,
            current_pct=80,
            adept_pct=95,
            category="combat",
        )
        self.db.upsert_skill("Warrior", "Skill", 15, "dual wield", 95)
        self.db.upsert_character_skill(
            char_name="Arthas",
            class_name="Warrior",
            skill_type="Skill",
            skill_name="dual wield",
            unlocked_level=15,
            current_pct=70,
            adept_pct=95,
            category="combat",
        )

        # Seed 2H weapon vs 1H sword + shield + hold orb using real BotDatabase.upsert_item schema
        k_2h = self.db.upsert_item(
            name="a heavy two-handed claymore",
            keywords="claymore",
            item_type="weapon",
            wear_location="wield",
            special_properties="two-handed",
            raw_identify_text="Damage is 10 to 20. Two-handed sword.",
            source="test",
            stats=[("Damage is", "10 to 20"), ("Weight", "18"), ("Level", "15")],
        )
        k_1h = self.db.upsert_item(
            name="a mithril longsword",
            keywords="longsword",
            item_type="weapon",
            wear_location="wield",
            raw_identify_text="Damage is 8 to 16. Weapon type: sword.",
            source="test",
            stats=[("Damage is", "8 to 16"), ("Affects hitroll", "3"), ("Weight", "8")],
        )
        k_sh = self.db.upsert_item(
            name="a steel tower shield",
            keywords="shield",
            item_type="armor",
            wear_location="shield",
            source="test",
            stats=[("Armor class", "12"), ("Affects hp", "20"), ("Weight", "10")],
        )
        k_hd = self.db.upsert_item(
            name="an amber orb",
            keywords="orb",
            item_type="treasure",
            wear_location="hold",
            source="test",
            stats=[("Affects damroll", "3"), ("Affects hp", "15"), ("Weight", "2")],
        )

        sent: list[str] = []

        async def eq_transport(cmd: str) -> list[str]:
            sent.append(cmd)
            if cmd.startswith("worth"):
                return ["Hitroll: 12  Damroll: 12  Alignment: 500  Armor: -20"]
            if cmd.startswith("sell rusted"):
                return ["Merchant says, 'I don't buy armor here.'"]
            if cmd.startswith("sell cursed"):
                return ["You can't let go of it! It is cursed!"]
            if cmd.startswith("sell iron"):
                return ["Merchant gives you 15 gold coins."]
            if cmd == "list":
                return ["[ 1 30 gold ] a steel helm"]
            if cmd.startswith("buy"):
                return ["You cannot afford a steel helm."]
            if cmd.startswith("remove "):
                return ["You stop using a heavy two-handed claymore."]
            if cmd.startswith("wield "):
                return [f"You wield {cmd.split(' ', 1)[1]}."]
            if cmd.startswith("wear "):
                return [f"You wear {cmd.split(' ', 1)[1]}."]
            if cmd.startswith("hold "):
                return [f"You hold {cmd.split(' ', 1)[1]}."]
            return ["Ok."]

        gate = CommandGate(self.db, eq_transport, clock=self.clock)
        eq = EquipmentManager(self.db, gate, clock=self.clock, wall_clock=self.clock)

        # weapon_skill_bonus (80% -> (80-50)//10 = 3 -> 3/2 + 3//4 = 1.5)
        ws = eq.weapon_skill_bonus(
            {"name": "a mithril longsword", "item_name": "a mithril longsword", "raw_identify_text": "Weapon type: sword."}
        )
        self.assertEqual(ws["bonus"], 3)
        self.assertAlmostEqual(ws["raw_score_bonus"], 1.5)

        # Joint hand cluster prefers 1H + shield + hold over lone 2H weapon
        loadout = eq.best_known_loadout()
        self.assertEqual(loadout["wield"]["item_key"], k_1h)
        self.assertEqual(loadout["shield"]["item_key"], k_sh)
        self.assertEqual(loadout["hold"]["item_key"], k_hd)

        # apply_best_known_loadout swaps cleanly out of equipped 2H weapon
        self.db.upsert_equipped_gear(
            slot="wield",
            item_key=k_2h,
            item_name="a heavy two-handed claymore",
            keyword="claymore",
            score=10.0,
        )
        swap_res = asyncio.run(
            eq.apply_best_known_loadout(
                available_item_names={"a mithril longsword", "a steel tower shield", "an amber orb"},
                inspect_bags=False,
            )
        )
        self.assertIn("remove claymore", sent)
        self.assertTrue(any(e["slot"] == "wield" for e in swap_res["equipped"]))

        # Permanent unwearable vs transient
        eq.mark_item_unwearable("cursed ring", reason="zapped by alignment")
        self.assertTrue(eq.is_item_unwearable("cursed ring"))
        ok_wear, why_wear = eq.check_item_restrictions({"name": "cursed ring", "identified": True})
        self.assertFalse(ok_wear)
        self.assertIn("cached_item_restriction", why_wear or "")

        # Merchant economy guards: refused category, nodrop, copy cap=2, confirmed coin credit, list refresh on cant_afford
        s1 = asyncio.run(eq.sell_item_to_merchant("shop_1", "rusted vest", "rusted", item_type="armor"))
        self.assertFalse(s1["sold"])
        self.assertEqual(s1["reason"], "merchant_refused")
        ok_again, why_again = eq.can_sell_to_merchant("shop_1", "other armor", item_type="armor")
        self.assertFalse(ok_again)
        self.assertIn("merchant_refused_type:armor", why_again)

        s_nodrop = asyncio.run(eq.sell_item_to_merchant("shop_1", "cursed dagger", "cursed"))
        self.assertEqual(s_nodrop["reason"], "nodrop")
        self.assertTrue(eq.is_item_nodrop("cursed dagger"))

        # Copy cap = 2
        s_ok1 = asyncio.run(eq.sell_item_to_merchant("shop_1", "iron shard", "iron", item_type="trash", max_copies=2))
        s_ok2 = asyncio.run(eq.sell_item_to_merchant("shop_1", "iron shard", "iron", item_type="trash", max_copies=2))
        s_cap = asyncio.run(eq.sell_item_to_merchant("shop_1", "iron shard", "iron", item_type="trash", max_copies=2))
        self.assertTrue(s_ok1["sold"])
        self.assertTrue(s_ok2["sold"])
        self.assertFalse(s_cap["sold"])
        self.assertIn("merchant_sell_cap_reached:2", s_cap["reason"])

        # Buy `cant_afford` refreshes `list` & updates CHA-keyed price quote + backs off
        r_room = self.db.upsert_room(3050, "Armory", "Midgaard", visited=True)
        self.db.update_character_vitals(room_vnum=3050, room_key=r_room)
        surv_o = SurvivalPlanner(self.db, gate, clock=self.clock, wall_clock=self.clock)
        comb_o = CombatEngine(self.db, gate, surv_o, clock=self.clock)
        skills_o = SkillsManager(self.db, gate, surv_o)
        map_o = WorldMapper(self.db, gate, mirror_to_mudlet=False, clock=self.clock)
        cat_o = CatalogueManager(self.db, gate, surv_o)
        plan_o = TaskPlanner(self.db, surv_o, comb_o, skills_o, eq, mapper=map_o, catalogue=cat_o)
        plan_o.plan_next_task = lambda _st: PlannedTask(  # type: ignore[method-assign]
            task_type="gear_run",
            category="equipment",
            reason="test shop guard",
            target="a steel helm",
            metadata={"source_type": "shop", "source_name": "Armorer", "shop_key": "shop_1", "room_key": r_room, "price": 10, "currency": "gold"},
        )
        orch = BotOrchestrator(
            db=self.db,
            gate=gate,
            survival=surv_o,
            combat=comb_o,
            skills=skills_o,
            equipment=eq,
            mapper=map_o,
            catalogue=cat_o,
            planner=plan_o,
            clock=self.clock,
            wall_clock=self.clock,
        )
        orch.start("#botstart")
        asyncio.run(orch.step_once())
        quote = eq.get_shop_price_quote("shop_1", "a steel helm", price_kind="buy", charisma=14)
        self.assertIsNotNone(quote)
        assert quote is not None
        self.assertEqual(quote["price"], 30)
        self.assertEqual(quote["currency"], "gold")

    def test_real_log_wrapped_slist_and_crawler_wrong_class_isolation(self) -> None:
        root = Path(__file__).resolve().parent.parent
        gptr2_lines = (root / "knowledge" / "sources" / "gptr2.txt").read_text(encoding="utf-8", errors="replace").splitlines()[64:277]
        entries_g, unknown_g = parse_slist_block("Vampire", gptr2_lines)
        self.assertEqual(unknown_g, [])
        self.assertEqual(len(entries_g), 144)
        by_g = {e["name"].lower(): e for e in entries_g}
        self.assertIn("pugilism", by_g)
        self.assertTrue(by_g["pugilism"]["has_current"])
        self.assertEqual(by_g["create food"]["adept_pct"], 95)

        log_lines = (root / "knowledge" / "sources" / "gameplay_log_2026-12-20.txt").read_text(encoding="utf-8", errors="replace").splitlines()
        typo_block = log_lines[1352:1574]
        valid_block = log_lines[1577:1669]

        entries_a, unknown_a = parse_slist_block("psioncist", typo_block)
        self.assertEqual(unknown_a, [])
        self.assertEqual(len(entries_a), 158)
        self.assertTrue(all(e["has_current"] for e in entries_a))
        self.assertEqual({e["name"].lower(): e for e in entries_a}["piercing arms"]["min_pos"], "fighting")

        entries_b, unknown_b = parse_slist_block("Psionicist", valid_block)
        self.assertEqual(unknown_b, [])
        self.assertEqual(len(entries_b), 91)
        self.assertTrue(all(not e["has_current"] for e in entries_b))
        self.assertIn("dwarven", {e["name"].lower() for e in entries_b})

        # Crawler must refuse personal Format-A output returned for a wrong/misspelled class
        self.db.update_character_vitals(char_name="Kaelindra", class_name="Psionicist", level=15)

        async def crawl_transport(cmd: str) -> list[str]:
            if cmd.lower() == "slist psioncist":
                return typo_block
            if cmd.lower() == "slist psionicist":
                return valid_block
            return []

        gate = CommandGate(self.db, crawl_transport, clock=self.clock)
        crawler = MasterCrawler(self.db, gate, wall_clock=self.clock)
        asyncio.run(crawler._crawl_one_slist_row({"class_name": "psioncist"}, "Psionicist"))
        self.assertEqual(
            self.db.conn.execute("SELECT COUNT(*) FROM skills WHERE LOWER(class) = 'psioncist'").fetchone()[0],
            0,
        )
        row_status = self.db.conn.execute(
            "SELECT status, refusal_message FROM class_crawl_status WHERE LOWER(class_name) = 'psioncist'"
        ).fetchone()
        self.assertIsNotNone(row_status)
        assert row_status is not None
        self.assertEqual(row_status["status"], "refused_wrong_class")

        asyncio.run(crawler._crawl_one_slist_row({"class_name": "Psionicist"}, "Psionicist"))
        self.assertEqual(
            self.db.conn.execute("SELECT COUNT(*) FROM skills WHERE LOWER(class) = 'psionicist'").fetchone()[0],
            91,
        )

    def test_cartobot_source3_precedence_and_local_poison_warmup_killtrack(self) -> None:
        # 1. The authoritative source3 bundle already contains dodbot.py;
        # source1 disk supplements must not override it.
        imp = import_cartobot_bundle(self.db)
        self.assertTrue(imp.get("active_source3_import"))
        self.assertEqual(imp.get("disk_supplements") or [], [])
        disk_claims = query_imported_cartobot_knowledge(self.db, origin="cartobot_tested", limit=500)
        keys = {(c.get("metadata") or {}).get("import_key") for c in disk_claims}
        # Source3 is authoritative: source1 disk supplements must not be
        # silently imported under legacy keys. The gameplay checks below test
        # the local poison/warmup behavior independently of legacy provenance.
        for legacy_key in (
            "cb_disk_wants_poison_light_fly",
            "cb_disk_hit_margin_and_killtrack_100",
            "cb_disk_warmup_and_combat_skills",
            "cb_disk_align_barred_and_negative_hit_dam",
            "cb_disk_worn_pay_stay_rotation",
        ):
            self.assertNotIn(legacy_key, keys)

        # 2. DoD standalone poison tick cues detected by CombatEngine & wake SLEEP_HAZARD_RE
        gate = CommandGate(self.db, lambda _c: asyncio.sleep(0, result=[]), clock=self.clock)
        surv = SurvivalPlanner(self.db, gate, clock=self.clock, wall_clock=self.clock)
        combat = CombatEngine(self.db, gate, surv, clock=self.clock)
        combat.feed_line("You feel very sick.")
        self.assertIn("poison", self.db.get_kv("active_debuffs", []))
        combat._clear_debuff("poison")
        combat.feed_line("You shiver and suffer.")
        self.assertIn("poison", self.db.get_kv("active_debuffs", []))
        self.assertIsNotNone(SLEEP_HAZARD_RE.search("You feel very sick."))
        self.assertIsNotNone(SLEEP_HAZARD_RE.search("You shiver and suffer."))

        # 3. Pre-fight warmup cooldowns (60s cramps, 4h rigorous) + expiry reset on muscles cooled down
        self.db.update_character_vitals(char_name="Squishums", class_name="Warrior", level=10)
        self.db.upsert_skill("Warrior", "Skill", 5, "warmup", 95)
        self.db.upsert_character_skill(
            char_name="Squishums", class_name="Warrior", skill_type="Skill",
            skill_name="warmup", unlocked_level=5, current_pct=50, adept_pct=95, category="combat",
        )
        replies = iter([
            ["You launch yourself into a series of warm-up exercises but you develop cramps in your side."],
            ["You launch yourself into a series of rigorous warm-up exercises."],
        ])
        w_gate = CommandGate(self.db, lambda _c: asyncio.sleep(0, result=next(replies)), clock=self.clock)
        w_skills = SkillsManager(self.db, w_gate, surv, wall_clock=self.clock)
        w_fail = asyncio.run(w_skills.use_frenzy_warcry())
        self.assertFalse(w_fail["activated"])
        self.assertEqual(w_fail["command"], "warmup")
        self.assertEqual(w_fail["cooldown_sec"], 60.0)
        self.clock.advance(61.0)
        w_ok = asyncio.run(w_skills.use_frenzy_warcry())
        self.assertTrue(w_ok["activated"])
        self.assertEqual(w_ok["cooldown_sec"], 14400.0)
        combat.feed_line("Your muscles have cooled down.")
        self.assertIsNone(self.db.get_kv("skills:warmup_cooldown_until_utc"))

        # 4. Killtrack distinct-mob-kind FIFO ring with SMAUG // 100 cap
        hm = HuntingManager(self.db, gate, wall_clock=self.clock)
        self.assertEqual(hm.compute_killtrack_size(50), 13)
        for _ in range(16):
            hm.record_kill_in_ring("forest rabbit", level=50, xp_gained=10)
        self.assertTrue(hm.is_mob_killtrack_exhausted("forest rabbit"))
        for idx in range(13):
            hm.record_kill_in_ring(f"meadow deer {idx}", level=50, xp_gained=10)
        self.assertFalse(hm.is_mob_killtrack_exhausted("forest rabbit"))

    def test_lv5_equipment_good_quest_bleed_negative_weapon_and_unreachable_quest_failure(self) -> None:
        r_town = self.db.upsert_room(1716, "Training Room", "Hobgoblin Keep", visited=True)
        self.db.upsert_area("Hobgoblin Keep", "{ 1 10} Hobgoblin Keep", level_range="1-10", rec_min_level=1, rec_max_level=10)
        self.db.update_character_vitals(
            char_name="Squishums", class_name="Warrior", level=5,
            hp_cur=110, hp_max=110, resource_type="mana", resource_cur=80, resource_max=80,
            mv_cur=120, mv_max=120, practice_points=0,
            room_vnum=1716, room_title="Training Room", room_area="Hobgoblin Keep", room_key=r_town,
        )
        self.db.upsert_rating_scale(rating_word="Good", numeric_rank=4, category="Equipment")
        self.db.upsert_quest_catalog_entry(
            title="High Keep Trial",
            keyword="HIGHKEEP",
            story_text="Defeat Yigos at level 8.",
            suggested_level="8",
            difficulty="Easy",
            quest_points_rating="Good",
            mobiles_rating="Easy",
            puzzle_rating=None,
            puzzle_note=None,
            overall_rating="Good",
            equipment_rating="Good",
            equipment_note="Awards warlord medallion",
            raw_text="Equipment : Good (Awards warlord medallion)\n",
        )
        wield_k = self.db.upsert_item(
            name="a fine steel sword", keywords="steel sword", item_type="weapon",
            wear_location="wield", level=3, weight=5,
            raw_identify_text="Object 'a fine steel sword' is type weapon.\n",
            stats=[("Damage Average", "10"), ("Hitroll", "1"), ("Damroll", "1")],
        )
        self.db.upsert_equipped_gear(
            slot="wield", item_key=wield_k, item_name="a fine steel sword", keyword="sword", score=20.0,
        )
        bad_wpn_k = self.db.upsert_item(
            name="a brutal heavy mace", keywords="heavy mace", item_type="weapon",
            wear_location="wield", level=4, weight=10,
            raw_identify_text="Object 'a brutal heavy mace' is type weapon.\n",
            stats=[("Damage Average", "22"), ("Hitroll", "-3"), ("Damroll", "1")],
        )
        gate = CommandGate(self.db, lambda _c: asyncio.sleep(0, result=[]), clock=self.clock)
        surv = SurvivalPlanner(self.db, gate, clock=self.clock, wall_clock=self.clock)
        combat = CombatEngine(self.db, gate, surv, clock=self.clock)
        skills = SkillsManager(self.db, gate, surv, wall_clock=self.clock)
        equip = EquipmentManager(self.db, gate, surv)
        eq_bad = asyncio.run(equip.equip_if_upgrade("mace", bad_wpn_k))
        self.assertFalse(eq_bad["equipped"])
        self.assertEqual(eq_bad["reason"], "negative_hitroll_damroll_weapon")

        wishlist = equip.refresh_want_list()
        self.assertFalse(any(w.get("source_type") == "quest" for w in wishlist))
        self.db.set_kv("active_hunt_target", "hobgoblin")
        self.db.set_kv("active_hunt_area", "Hobgoblin Keep")
        self.db.upsert_mob("hobgoblin", mob_level=4)
        self.db.record_mob_spawn("hobgoblin", r_town, 1716, "Hobgoblin Keep")

        bosses = BossEngine(self.db, gate, surv, skills=skills, clock=self.clock)
        learning = LearningEngine(self.db, clock=self.clock)
        mapper = WorldMapper(self.db, gate, mirror_to_mudlet=False, clock=self.clock)
        cat_mgr = QuestCatalogManager(self.db)
        qm = QuestManager(self.db, gate, surv, learning=learning, catalogue=cat_mgr, combat=combat, skills=skills, bosses=bosses)
        hm = HuntingManager(self.db, gate, bosses=bosses, combat=combat, skills=skills, wall_clock=self.clock)
        planner = TaskPlanner(
            self.db, surv, combat, skills, equip, quests=qm, learning=learning,
            mapper=mapper, bosses=bosses, hunting=hm, quest_priority_min_level=80,
        )
        rg = planner._quest_reward_goal_matches(self.db.get_character_state())
        self.assertFalse(rg["active"])
        task = planner.plan_next_task(self.db.get_character_state())
        self.assertNotEqual(task.task_type, "quest")
        self.assertEqual(task.category, "hunting")

        # Unreachable visit quest must record failure & executed=False, never success=True
        self.db.conn.execute("DELETE FROM quest_catalog")
        self.db.update_character_vitals(level=85)
        self.db.upsert_quest_record(
            "Far Shrine Visit", "Far Shrine Visit", source_type="clerk",
            status="pending", quest_type="visit_location", objective_type="visit_location",
            room_hint="Far Shrine Altar", target_area="Void",
        )
        sup = ActivePlaySupervisor(self.db, gate, clock=self.clock)
        orch = BotOrchestrator(
            db=self.db, gate=gate, survival=surv, combat=combat, skills=skills,
            equipment=equip, mapper=mapper, catalogue=None, planner=planner,
            quests=qm, learning=learning, bosses=bosses, supervisor=sup, clock=self.clock,
        )
        orch.start("#botstart")
        res = asyncio.run(orch.step_once())
        self.assertFalse(res["executed"])
        self.assertEqual((res.get("outcome") or {}).get("reason"), "visit_destination_unreachable")
        lesson_rows = self.db.conn.execute(
            "SELECT outcome, success_count, fail_count FROM lessons"
        ).fetchall()
        self.assertTrue(any(r["outcome"] == "visit_destination_unreachable" and int(r["fail_count"]) >= 1 and int(r["success_count"]) == 0 for r in lesson_rows))

    def test_kzi_expired_corpse_recovery_clears_records_failure_and_regears(self) -> None:
        r_keep = self.db.upsert_room(1730, "Magical Room", "Hobgoblin Keep", visited=True)
        self.db.update_character_vitals(
            char_name="Loriska",
            race="Drow",
            class_name="Cleric",
            level=5,
            hp_cur=64,
            hp_max=64,
            resource_type="mana",
            resource_cur=146,
            resource_max=146,
            mv_cur=240,
            mv_max=240,
            room_vnum=1730,
            room_title="Magical Room",
            room_area="Hobgoblin Keep",
            room_key=r_keep,
        )
        self.db.set_kv(
            "corpse_recovery",
            {
                "active": True,
                "room_vnum": 1730,
                "room_key": r_keep,
                "deadline_utc": self.clock() - 1.0,
                "death_utc": self.clock() - 901.0,
            },
        )
        gate = CommandGate(self.db, lambda _c: asyncio.sleep(0, result=["Ok."]), clock=self.clock)
        surv = SurvivalPlanner(self.db, gate, clock=self.clock, wall_clock=self.clock)
        comb = CombatEngine(self.db, gate, surv, clock=self.clock)
        skills = SkillsManager(self.db, gate, surv, wall_clock=self.clock)
        equip = EquipmentManager(self.db, gate, surv)
        mapper = WorldMapper(self.db, gate, mirror_to_mudlet=False, clock=self.clock)
        ar = AreaReadinessManager(self.db)
        planner = TaskPlanner(self.db, surv, comb, skills, equip, mapper=mapper, area_readiness=ar)
        sup = ActivePlaySupervisor(self.db, gate, clock=self.clock)
        orch = BotOrchestrator(
            db=self.db, gate=gate, survival=surv, combat=comb, skills=skills,
            equipment=equip, mapper=mapper, catalogue=None, planner=planner, supervisor=sup, clock=self.clock,
        )
        orch.start("#botstart")
        res1 = asyncio.run(orch.step_once())
        self.assertEqual(res1.get("task"), "corpse_recovery")
        self.assertFalse((res1.get("outcome") or {}).get("recovered"))
        self.assertEqual((res1.get("outcome") or {}).get("outcome"), "expired")
        self.assertFalse((self.db.get_kv("corpse_recovery", {}) or {}).get("active", False))
        self.assertIsNotNone(self.db.get_kv("regear_plan", None))
        lesson_rows = self.db.conn.execute("SELECT outcome, success_count, fail_count FROM lessons").fetchall()
        self.assertTrue(any(r["outcome"] == "expired" and int(r["fail_count"]) >= 1 and int(r["success_count"]) == 0 for r in lesson_rows))

        # Backoff suppresses active corpse_recovery loop when failed without clearing
        self.db.set_kv(
            "corpse_recovery",
            {"active": True, "room_vnum": 9999, "room_key": "9999::Far::Nowhere", "deadline_utc": self.clock() + 300.0},
        )
        gate.record_failure("recover_corpse", "no_path", cooldown_key="survival:corpse_recovery_backoff")
        next_t = planner.plan_next_task(self.db.get_character_state())
        self.assertNotEqual(next_t.task_type, "corpse_recovery")

    def test_kzi_bare_recall_menu_learns_flag_and_falls_through(self) -> None:
        r_keep = self.db.upsert_room(1730, "Magical Room", "Hobgoblin Keep", visited=True)
        self.db.update_character_vitals(
            char_name="Loriska",
            race="Drow",
            class_name="Cleric",
            level=13,
            hp_cur=100,
            hp_max=100,
            resource_type="mana",
            resource_cur=200,
            resource_max=200,
            mv_cur=240,
            mv_max=240,
            room_vnum=1730,
            room_key=r_keep,
        )
        self.db.upsert_skill("Cleric", "Spell", 13, "word of recall", 95)
        self.db.upsert_character_skill(
            char_name="Loriska", class_name="Cleric", skill_type="spell",
            skill_name="word of recall", unlocked_level=13, current_pct=80, adept_pct=95, category="spell",
        )
        sent: list[str] = []

        async def _transport(cmd: str) -> list[str]:
            sent.append(cmd)
            if cmd == "recall":
                return ["Possible recall locations:", "  1 -- Hilorex", "Recall point set to: Hilorex"]
            if "word of recall" in cmd:
                return ["Recall Altar", "You stand before an ornate altar.", "[Exits: north south]"]
            return ["Ok."]

        gate = CommandGate(self.db, _transport, clock=self.clock)
        surv = SurvivalPlanner(self.db, gate, clock=self.clock, wall_clock=self.clock)
        mapper = WorldMapper(self.db, gate, mirror_to_mudlet=False, clock=self.clock)
        res = asyncio.run(surv.attempt_recall_escape(mapper=mapper, skip_if_at_hub=False))
        self.assertTrue(res["recalled"])
        self.assertEqual(res["method"], "word_of_recall")
        self.assertTrue(bool(self.db.get_kv("plain_recall_sets_point_only", False)))
        self.assertIn("recall", sent)
        self.assertIn("cast 'word of recall'", sent)

        # AreaLadderManager also learns and falls through when bare recall returns menu
        self.db.set_kv("plain_recall_sets_point_only", False)
        ladder = AreaLadderManager(self.db, gate, clock=self.clock)
        ret = asyncio.run(ladder.retreat_from_roaming_aggro(mapper=mapper))
        self.assertTrue(ret["retreated"])
        self.assertTrue(bool(self.db.get_kv("plain_recall_sets_point_only", False)))

        # BotOrchestrator._run_no_task_recovery skips bare "recall" once plain_recall_sets_point_only is True
        sent.clear()
        comb = CombatEngine(self.db, gate, surv, clock=self.clock)
        skills = SkillsManager(self.db, gate, surv, wall_clock=self.clock)
        equip = EquipmentManager(self.db, gate, surv)
        planner = TaskPlanner(self.db, surv, comb, skills, equip, mapper=mapper)
        orch = BotOrchestrator(
            db=self.db, gate=gate, survival=surv, combat=comb,
            skills=skills, equipment=equip, mapper=mapper, catalogue=None, planner=planner, clock=self.clock,
        )
        orch._no_task_recovery_count = 3  # index 3 normally maps to "recall"
        asyncio.run(orch._run_no_task_recovery())
        self.assertNotIn("recall", sent)

    def test_kzi_mudlet_map_conflict_warning_deduplicated_on_reconnect(self) -> None:
        rooms = [
            {"room_key": "1716::Underground Hideout::Hobgoblin Keep", "vnum": 1716, "title": "Underground Hideout", "area": "Hobgoblin Keep", "dangerous": 0},
            {"room_key": "1716::Training Room::Hobgoblin Keep", "vnum": 1716, "title": "Training Room", "area": "Hobgoblin Keep", "dangerous": 0},
        ]
        builder = MudletMapBuilder(self.db)
        with self.assertLogs("dod_mudlet_map", level="WARNING") as cm1:
            built1 = builder.build_operations(rooms=rooms)
        self.assertTrue(any("#1716" in msg for msg in cm1.output))
        self.assertTrue(any(op.get("op") == "flag_title_change" and op.get("vnum") == 1716 for op in built1.ops))

        # Second reconnect sync on same builder must NOT re-emit duplicate #1716 warnings/flags
        with self.assertNoLogs("dod_mudlet_map", level="WARNING"):
            built2 = builder.build_operations(rooms=rooms)
        self.assertFalse(any(op.get("op") == "flag_title_change" and op.get("vnum") == 1716 for op in built2.ops))

    def test_kzi_cleric_heals_create_food_magical_and_stream_parser(self) -> None:
        r_keep = self.db.upsert_room(1730, "Magical Room", "Hobgoblin Keep", visited=True)
        self.db.update_character_vitals(
            char_name="Loriska",
            race="Drow",
            class_name="Cleric",
            level=5,
            hp_cur=64,
            hp_max=64,
            resource_type="mana",
            resource_cur=146,
            resource_max=146,
            mv_cur=240,
            mv_max=240,
            room_vnum=1730,
            room_key=r_keep,
        )
        for sp_name, pct, ulvl in (("cure light", 21, 1), ("cure serious", 19, 5), ("create food", 29, 3)):
            self.db.upsert_character_skill(
                char_name="Loriska", class_name="Cleric", skill_type="spell",
                skill_name=sp_name, unlocked_level=ulvl, current_pct=pct, adept_pct=75, category="spell",
            )

        # Full-pack create food with (Magical) prefix -> stow non-food item into backpack -> get fig -> eat fig
        inv_items = [
            "a sturdy leather backpack",
            "a wooden buckler",
            "an orc's ring",
            "an iron bracer",
            "a leather waterskin",
        ]
        floor_items: list[str] = []
        cmds: list[str] = []

        async def _food_transport(cmd: str) -> list[str]:
            cmds.append(cmd)
            low = cmd.lower()
            if low == "cast 'create food'":
                floor_items.append("A (Magical) delicious fig")
                return ["A (Magical) delicious fig suddenly appears."]
            if low.startswith("get "):
                if len(inv_items) >= 5:
                    return ["A (Magical) delicious fig: you can't carry that many items."]
                if floor_items:
                    got = floor_items.pop(0)
                    inv_items.append(got)
                    return [f"You get {got}."]
                return ["You see nothing like that here."]
            if low.startswith("inventory"):
                return [f"You are carrying ({len(inv_items)}/5):"] + [f"  {x}" for x in inv_items]
            if low.startswith("put "):
                toks = low.split()
                for idx, x in enumerate(inv_items):
                    if toks[1] in x.lower():
                        inv_items.pop(idx)
                        return [f"You put {x} in a sturdy leather backpack."]
                return ["Put what in where?"]
            if low.startswith("eat "):
                return ["You eat A (Magical) delicious fig.", "You are full."]
            return ["Ok."]

        gate = CommandGate(self.db, _food_transport, clock=self.clock)
        surv = SurvivalPlanner(self.db, gate, clock=self.clock, wall_clock=self.clock)
        comb = CombatEngine(self.db, gate, surv, clock=self.clock)
        skills = SkillsManager(self.db, gate, surv, wall_clock=self.clock)
        equip = EquipmentManager(self.db, gate, surv)
        mapper = WorldMapper(self.db, gate, mirror_to_mudlet=False, clock=self.clock)
        ar = AreaReadinessManager(self.db)
        planner = TaskPlanner(self.db, surv, comb, skills, equip, mapper=mapper, area_readiness=ar)
        orch = BotOrchestrator(
            db=self.db, gate=gate, survival=surv, combat=comb,
            skills=skills, equipment=equip, mapper=mapper, catalogue=None, planner=planner, clock=self.clock,
        )

        st = self.db.get_character_state()
        needs = planner.assess_needs(st)
        self.assertNotIn("low_heals", needs["lacks"])
        self.assertIn("heals", needs["satisfied"])
        lacks_o, ok_o, _ = orch._compute_needs(st)
        self.assertNotIn("low_heals", lacks_o)
        self.assertIn("heals", ok_o)

        food_res = asyncio.run(surv.satisfy_hunger(mapper=mapper, allow_remote_resupply=False))
        self.assertTrue(food_res.satisfied)
        self.assertTrue(any(c.startswith("put ") and ("backpack" in c or "pack" in c) for c in cmds))
        self.assertTrue(any(c.startswith("eat ") for c in cmds))

        # StreamParser coverage of real kzi.txt + 2026-12-20#23-05-18.txt lines
        sp = StreamParser()
        p_ev = sp.feed_line("<383/383 276/276m 380mv 11730738/1579262 -1000 > [day]", "<383/383 276/276m 380mv 11730738/1579262 -1000 > [day]")
        self.assertEqual(p_ev[0].kind, "prompt_standard")
        self.assertEqual(p_ev[0].data["hp_cur"], 383)
        self.assertEqual(p_ev[0].data["resource_cur"], 276)
        for sample in (
            "No cantrip or skill affects you.",
            "Possible recall locations:",
            "  1 -- Hilorex",
            "Recall point set to: Hilorex",
            "The sun sets in the west.",
            "No help on that word.",
            "Config which option?",
            "You have 1 practice sessions left.",
            "Your body is moving at a normal rate.",
            "You feel great.",
        ):
            evs = sp.feed_line(sample, sample)
            self.assertNotEqual(evs[0].kind, "unknown", msg=f"Unexpected unknown for {sample!r}")


if __name__ == "__main__":
    unittest.main()
