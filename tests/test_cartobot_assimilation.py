"""Verification suite for full Cartobot knowledge & capability assimilation."""

from __future__ import annotations

import asyncio
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from dod_bot_pkg.area_readiness import AreaReadinessManager
from dod_bot_pkg.bosses import BossEngine
from dod_bot_pkg.brain import BotBrain
from dod_bot_pkg.combat import CombatEngine
from dod_bot_pkg.command_gate import CommandGate
from dod_bot_pkg.config import BotConfig
from dod_bot_pkg.db import BotDatabase
from dod_bot_pkg.equipment import EquipmentManager
from dod_bot_pkg.hunting import HuntingManager
from dod_bot_pkg.knowledge import (
    KnowledgeManager,
    get_claims_by_knowledge_origin,
    seed_cartobot_knowledge,
)
from dod_bot_pkg.ladder import KnatSurveyManager
from dod_bot_pkg.learning import LearningEngine
from dod_bot_pkg.login import LoginState
from dod_bot_pkg.mapper import SEARCH_GAP_SEC, SEARCH_MAX_PASSES, WorldMapper
from dod_bot_pkg.parser import (
    CORPSE_LOOT_COIN_RE,
    IN_BANK_RE,
    TYPE_SKIP_CMDS,
    extract_special_triggers,
    parse_fare_copper,
)
from dod_bot_pkg.run_analyzer import PERMANENT_TABLES
from dod_bot_pkg.skills import SkillsManager
from dod_bot_pkg.supplies import SuppliesManager, normalize_currency_to_copper
from dod_bot_pkg.survival import FEVER_TTL_SEC, SurvivalPlanner


class FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = float(start)

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> float:
        self.now += float(seconds)
        return self.now


class FakeUtcClock:
    def __init__(self, start: float = 1_760_000_000.0) -> None:
        self.now = float(start)

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> float:
        self.now += float(seconds)
        return self.now


class TestCartobotAssimilation(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "test_assim.db"
        self.clock = FakeClock()
        self.utc_clock = FakeUtcClock()
        self.db = BotDatabase(self.db_path, wall_clock=self.utc_clock)
        self.db.update_character_vitals(
            char_name="Kaelen",
            class_name="Warrior",
            race="Human",
            level=20,
            hp_cur=250,
            hp_max=250,
            resource_type="mana",
            resource_cur=100,
            resource_max=100,
            mv_cur=120,
            mv_max=120,
            alignment=300,
            gold=50,
            total_copper=5000,
            position="standing",
        )

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def _isolated_cfg(self, db_name: str = "brain.db") -> BotConfig:
        base = Path(self.tmp.name)
        return BotConfig(
            db_path=str(base / db_name),
            quest_report_path=str(base / "quest_report.txt"),
            knowledge_report_path=str(base / "knowledge_report.txt"),
            blood_report_path=str(base / "blood_report.txt"),
            supplies_report_path=str(base / "supplies_report.txt"),
            bootstrap_report_path=str(base / "bootstrap_report.txt"),
            catalogue_report_path=str(base / "catalogue_report.txt"),
            mastery_report_path=str(base / "mastery_report.txt"),
            knat_report_path=str(base / "knat_report.txt"),
            supervisor_report_path=str(base / "supervisor_report.txt"),
            fixes_report_path=str(base / "fixes_report.txt"),
            live_log_path=str(base / "live.log"),
        )

    # 1. Evidence-based damage-verb learning + confounding isolation + CombatEngine capture + permanent tables
    def test_01_damage_verb_single_attribution_vs_confounding_and_welford(self) -> None:
        self.assertIn("damage_verb_observations", PERMANENT_TABLES)
        self.assertIn("damage_verb_stats", PERMANENT_TABLES)

        # Two clean unconfounded observations for 'eviscerates'
        self.db.record_damage_verb_observation(
            raw_line="Orc captain's cleave EVISCERATES you!",
            plain_text="Orc captain's cleave EVISCERATES you!",
            verb="eviscerates",
            direction="incoming",
            attributed_hp_loss=42,
            hp_before=250,
            hp_after=208,
            hp_max=250,
            attributable=True,
            attribution_source="unconfounded_round_delta",
            confounded=False,
            player_level=20,
            mob_name="Orc captain",
        )
        self.db.record_damage_verb_observation(
            raw_line="Orc captain's cleave EVISCERATES you!",
            plain_text="Orc captain's cleave EVISCERATES you!",
            verb="eviscerates",
            direction="incoming",
            attributed_hp_loss=48,
            hp_before=208,
            hp_after=160,
            hp_max=250,
            attributable=True,
            attribution_source="unconfounded_round_delta",
            confounded=False,
            player_level=20,
            mob_name="Orc captain",
        )
        # Confounded multi-hit / self-heal event must NEVER estimate or split HP loss
        self.db.record_damage_verb_observation(
            raw_line="Orc captain's cleave EVISCERATES you!",
            plain_text="Orc captain's cleave EVISCERATES you!",
            verb="eviscerates",
            direction="incoming",
            attributed_hp_loss=99,  # intentionally passed; DB guard must null it because confounded=True
            hp_before=160,
            hp_after=100,
            hp_max=250,
            attributable=False,
            attribution_source="confounded",
            confounded=True,
            confound_reason="multi_hit_round",
            player_level=20,
            mob_name="Orc captain",
        )

        stats = self.db.get_damage_verb_stats("eviscerates", direction="incoming")
        self.assertEqual(len(stats), 1)
        st = stats[0]
        self.assertEqual(st["sample_count"], 3)
        self.assertEqual(st["clean_sample_count"], 2)
        self.assertEqual(st["confounded_sample_count"], 1)
        self.assertAlmostEqual(float(st["mean_dmg"]), 45.0, places=3)
        self.assertEqual(int(st["min_dmg"]), 42)
        self.assertEqual(int(st["max_dmg"]), 48)
        self.assertGreater(float(st["m2_dmg"]), 0.0)

        obs = self.db.get_damage_verb_observations(verb="eviscerates", attributable_only=False)
        self.assertEqual(len(obs), 3)
        conf_obs = [o for o in obs if o["confounded"]]
        self.assertEqual(len(conf_obs), 1)
        self.assertIsNone(conf_obs[0]["attributed_hp_loss"])

        # End-to-end CombatEngine round attribution: single-hit clean round vs multi-hit confounded round
        r_hall = self.db.upsert_room(1, "Keep Hall", "Keep", exits_raw="[south]", visited=True)
        self.db.update_character_vitals(room_key=r_hall, room_vnum=1, room_area="Keep", hp_cur=250, hp_max=250)
        gate = CommandGate(self.db, lambda _c: asyncio.sleep(0, result=[]), clock=self.clock)
        surv = SurvivalPlanner(self.db, gate, clock=self.clock, wall_clock=self.utc_clock)
        combat = CombatEngine(self.db, gate, surv, clock=self.clock, wall_clock=self.utc_clock)
        combat.replay_lines(
            [
                "<250/250hp 100/100bp 120mv 1000/5000 300 >[dusk]",
                "Orc captain's smash MUTILATES you!",
                "<220/250hp 100/100bp 120mv 1000/5000 300 >[dusk]",
                "Orc captain's slash maims you!",
                "Orc captain's bash maims you!",
                "<180/250hp 100/100bp 120mv 1000/5000 300 >[dusk]",
            ]
        )
        mutil_stats = self.db.get_damage_verb_stats("mutilates", direction="incoming")
        self.assertTrue(len(mutil_stats) >= 1)
        self.assertEqual(mutil_stats[0]["clean_sample_count"], 1)
        self.assertAlmostEqual(float(mutil_stats[0]["mean_dmg"]), 30.0, places=2)

        maim_obs = self.db.get_damage_verb_observations(verb="maims", direction="incoming")
        self.assertTrue(len(maim_obs) >= 2)
        self.assertTrue(all(bool(o["confounded"]) and o["attributed_hp_loss"] is None for o in maim_obs))

    # 2. CombatEngine round_worst, stun hold, light out, hallucination, flee pursuit & area callbacks
    def test_02_combat_round_worst_flee_suppressed_events_and_area_callbacks(self) -> None:
        r1 = self.db.upsert_room(100, "Goblin Lair", "Grotto", exits_raw="[east]", visited=True)
        r2 = self.db.upsert_room(101, "Side Tunnel", "Grotto", exits_raw="[west]", visited=True)
        self.db.upsert_area("Grotto", "")
        self.db.upsert_room_exit(r1, "east", r2, verified=True)
        self.db.update_character_vitals(room_key=r1, room_vnum=100, room_area="Grotto", hp_cur=250, hp_max=250)

        gate = CommandGate(self.db, lambda _c: asyncio.sleep(0, result=[]), clock=self.clock)
        surv = SurvivalPlanner(self.db, gate, clock=self.clock, wall_clock=self.utc_clock)
        readiness = AreaReadinessManager(self.db, bosses=BossEngine(self.db, gate, surv))
        combat = CombatEngine(
            self.db,
            gate,
            surv,
            area_readiness=readiness,
            clock=self.clock,
            wall_clock=self.utc_clock,
        )

        # Feed combat lines: stunned, light out, hallucinating, foe flees
        combat.feed_line("The flash leaves you STUNNED!")
        self.assertGreater(combat.stunned_until, self.clock())
        self.assertIsNotNone(self.db.get_kv("stun_hold_until_utc"))

        combat.feed_line("Your torch goes out.")
        self.assertTrue(combat.light_out)
        self.assertTrue(self.db.get_kv("light_out_pending"))

        combat.feed_line("You see pink elephants and walls are breathing!")
        self.assertGreater(combat.hallucinating_until, self.clock())
        self.assertIsNotNone(self.db.get_kv("hallucinating_until_utc"))

        # Nearby flee pursuit metadata captured when foe flees after departure direction
        combat.feed_line("A goblin leaves east.")
        combat.feed_line("A goblin flees head over heels!")
        self.assertIsNotNone(combat.last_fled_mob)
        self.assertEqual(combat.last_fled_mob["direction"], "east")

        # round_worst triggers flee when hp <= 2.5*round_worst, suppressed if foe nearly dead
        combat._ensure_fight("a goblin", "goblin")
        combat.active_fight.round_worst = 60
        self.db.update_character_vitals(hp_cur=140, hp_max=250, opponent_condition="wounded")
        flee_yes, why_yes = combat.should_flee()
        self.assertTrue(flee_yes)
        self.assertIn("round_worst_burst", str(why_yes))

        self.db.update_character_vitals(hp_cur=140, hp_max=250, opponent_condition="awful wounds")
        flee_suppressed, _ = combat.should_flee()
        self.assertFalse(flee_suppressed)

    # 3. Provenance preservation for Cartobot vs empirical knowledge
    def test_03_cartobot_knowledge_seeding_and_provenance_isolation(self) -> None:
        km = KnowledgeManager(self.db)
        sum1 = seed_cartobot_knowledge(km)
        self.assertGreaterEqual(sum1["claims_created"], 15)
        # Idempotent re-seed does not duplicate
        sum2 = seed_cartobot_knowledge(km)
        self.assertEqual(sum2["claims_created"], 0)

        tested = get_claims_by_knowledge_origin(self.db, "cartobot_tested")
        inferred = get_claims_by_knowledge_origin(self.db, "inferred")
        unverified = get_claims_by_knowledge_origin(self.db, "unverified")
        documented = get_claims_by_knowledge_origin(self.db, "documented")
        self.assertGreaterEqual(len(tested), 1)
        self.assertGreaterEqual(len(inferred), 1)
        self.assertGreaterEqual(len(unverified), 1)
        self.assertGreaterEqual(len(documented), 1)
        # Every seeded claim keeps non-empirical provenance distinct from live empirical measurements
        for c in tested + inferred + unverified + documented:
            self.assertNotEqual(c["source_type"], "empirical")
            self.assertFalse(bool((c.get("metadata") or {}).get("verified_locally")))

    # 4. Mapper: Limbo #2 escape, hallucination freeze, search bounds, 3-tuple portal unpack
    def test_04_mapper_limbo_escape_halluc_freeze_search_and_portal(self) -> None:
        self.assertEqual(SEARCH_MAX_PASSES, 3)
        self.assertEqual(SEARCH_GAP_SEC, 600.0)

        r_limbo = self.db.upsert_room(2, "Limbo", "Limbo", exits_raw="[none]", visited=True)
        r_myr = self.db.upsert_room(300, "Myrlith Square", "Myrlith", description="Real square.", exits_raw="[north]", visited=True)
        r_portal_dest = self.db.upsert_room(400, "Blocked Isle", "Abyss", exits_raw="[south]", visited=True)
        self.db.upsert_area("Abyss", "", rec_min_level=45, rec_max_level=60)
        self.db.update_area_safety("Abyss", safety="danger", safe_min_level=45)
        self.db.update_character_vitals(room_key=r_limbo, room_vnum=2, room_area="Limbo", position="sleeping", level=10)

        sent: list[str] = []
        halluc_look = False

        async def transport(cmd: str) -> list[str]:
            sent.append(cmd)
            if cmd == "myrlith":
                self.db.update_character_vitals(room_key=r_myr, room_vnum=300, room_area="Myrlith", position="standing")
                return ["Myrlith Square", "Real square.", "[Exits: north]", "<250/250hp 100/100m 120mv Room: <#300> >"]
            if cmd == "look":
                cur = self.db.get_character_state().get("room_vnum")
                if cur == 2:
                    return ["Limbo", "Void.", "[Exits: none]"]
                if halluc_look:
                    return ["Purple Phantasm Room", "Walls are melting!", "[Exits: up down]"]
                return ["Myrlith Square", "Real square.", "[Exits: north]"]
            return ["Ok."]

        gate = CommandGate(self.db, transport, clock=self.clock)
        surv = SurvivalPlanner(self.db, gate, clock=self.clock, wall_clock=self.utc_clock)
        readiness = AreaReadinessManager(self.db, bosses=BossEngine(self.db, gate, surv))
        mapper = WorldMapper(
            self.db,
            gate,
            clock=self.clock,
            wall_clock=self.utc_clock,
            area_readiness=readiness,
        )
        mapper.current_room_key = r_limbo

        esc = asyncio.run(mapper.escape_pocket())
        self.assertTrue(esc["escaped"])
        self.assertEqual(esc["method"], "limbo_myrlith")
        self.assertEqual(sent[:3], ["wake", "stand", "myrlith"])
        self.assertEqual(self.db.get_character_state()["room_key"], r_myr)

        # Hallucination freezes room title/description/exits overwrite during sync_current_room
        halluc_look = True
        self.db.set_kv("hallucinating_until_utc", self.utc_clock() + 300.0)
        sync_h = asyncio.run(mapper.sync_current_room("Myrlith"))
        self.assertEqual(sync_h, r_myr)
        preserved = self.db.get_room(r_myr)
        self.assertEqual(preserved["title"], "Myrlith Square")
        self.assertEqual(preserved["description"], "Real square.")
        self.assertEqual(preserved["exits_raw"], "[Exits: north]")
        self.assertIsNone(self.db.get_room("300::Purple Phantasm Room::Myrlith"))
        self.db.set_kv("hallucinating_until_utc", None)
        halluc_look = False

        # Portal unpacks 3-tuple from AreaReadinessManager.can_enter_area cleanly without ValueError
        res_port = asyncio.run(
            mapper.traverse_portal({"room_key": r_myr, "portal_cmd": "enter portal", "dest_area": "Abyss"})
        )
        self.assertFalse(res_port["traversed"])
        self.assertIn("unsafe_dest_area", res_port["reason"])
        self.assertNotEqual(r_portal_dest, r_myr)

    # 5. Area readiness REOPEN_MARGIN & hub immunity
    def test_05_area_readiness_reopen_margin(self) -> None:
        self.db.upsert_area("Cursed Bog", "", rec_min_level=10, rec_max_level=20)
        self.db.upsert_room(301, "Knat Hub", "Knat", exits_raw="[south]", visited=True)
        self.db.conn.execute("UPDATE rooms SET is_hub_room = 1 WHERE room_key = '301::Knat Hub::Knat'")
        self.db.conn.commit()
        gate = CommandGate(self.db, lambda _c: asyncio.sleep(0, result=[]), clock=self.clock)
        surv = SurvivalPlanner(self.db, gate, clock=self.clock, wall_clock=self.utc_clock)
        ar = AreaReadinessManager(self.db, bosses=BossEngine(self.db, gate, surv))
        self.assertEqual(ar.REOPEN_MARGIN, 2)
        ar.record_verified_area_escape("Cursed Bog", method="walk_out")

        q_res = ar.auto_avoid_area_if_needed("Cursed Bog", reason="death", threshold=1, until_level=20)
        self.assertTrue(q_res["quarantined"])
        self.assertEqual(q_res["reopen_at_level"], 22)

        allowed20, reasons20, _ = ar.can_enter_area("Cursed Bog", char_level=20)
        self.assertFalse(allowed20)
        self.assertTrue(any("area_quarantined" in r for r in reasons20))

        # Level 22 satisfies REOPEN_MARGIN=2 and auto-reopens Cursed Bog
        self.db.update_character_vitals(level=22)
        allowed22, _, _ = ar.can_enter_area("Cursed Bog", char_level=22)
        self.assertTrue(allowed22)

    # 6. Equipment stacked prefix flags, blank line guard, and corpse coins-left bag stow
    def test_06_equipment_stacked_flags_blank_slot_and_coins_left_bag_stow(self) -> None:
        sent: list[str] = []

        async def transport(cmd: str) -> list[str]:
            sent.append(cmd)
            if cmd == "help sacrifice":
                return ["Syntax: sacrifice <corpse> or sac <corpse>."]
            if cmd == "get coins corpse":
                if "put scroll pack" not in sent:
                    return ["coins: you can't carry that many items."]
                return ["You get 25 copper pieces from the corpse of orc."]
            if cmd.startswith("put "):
                return ["You put a scroll of recall in a leather pack."]
            if cmd in ("sac corpse", "sacrifice corpse"):
                return ["The gods give you 10 copper coins for your sacrifice."]
            return ["Ok."]

        gate = CommandGate(self.db, transport, clock=self.clock)
        surv = SurvivalPlanner(self.db, gate, clock=self.clock)
        eq = EquipmentManager(self.db, gate, surv, clock=self.clock)

        parsed_eq = eq.parse_equipment_output(
            [
                "<used as light>     (Glowing) (Humming) (Invis) an enchanted lantern",
                "<wielded>           (Magic) a jagged obsidian blade",
                "<worn on body>      ",  # blank slot guard must not insert empty item row
            ]
        )
        self.assertEqual(parsed_eq.get("light"), "an enchanted lantern")
        self.assertEqual(parsed_eq.get("wield"), "a jagged obsidian blade")
        self.assertEqual(len(parsed_eq), 2)

        self.db.set_kv(
            "carried_bag_contents",
            {"pack": {"bag_name": "a leather pack", "bag_keyword": "pack", "items": []}},
        )
        self.db.set_inventory_snapshot(
            [
                {"name": "a leather pack", "keyword": "pack"},
                {"name": "a scroll of recall", "keyword": "scroll"},
            ],
        )
        sac = asyncio.run(eq.verify_and_sacrifice_corpse(mob_name="orc"))
        self.assertTrue(sac["sacrificed"])
        self.assertIn("put scroll pack", sent)
        self.assertEqual(sac["stowed_for_coins"], ["scroll"])

    # 7. Currency electrum=50c, bank In the bank slicing, special trigger TYPE_SKIP_CMDS & night shop closure
    def test_07_electrum_in_bank_slicing_type_skip_and_night_shop_cooldown(self) -> None:
        self.assertEqual(normalize_currency_to_copper(2, "electrum"), 100)
        self.assertEqual(parse_fare_copper("Toll is 2 ep"), 100)
        self.assertEqual(parse_fare_copper("Fare is 1 platinum coin"), 500)
        m_coin = CORPSE_LOOT_COIN_RE.match("You get 4 electrum pieces from the corpse of a bandit.")
        self.assertIsNotNone(m_coin)
        self.assertEqual(m_coin.group(2).lower(), "electrum")

        # IN_BANK_RE slices only bank portion, never counting carried gold before 'In the bank:'
        self.assertIsNotNone(IN_BANK_RE.search("Carrying 999 gold coins. In the bank: 10 gold, 2 electrum."))
        gate_b = CommandGate(self.db, lambda _c: asyncio.sleep(0, result=[]), clock=self.clock)
        knat = KnatSurveyManager(self.db, gate_b, config=self._isolated_cfg("knat.db"), clock=self.clock, wall_clock=self.utc_clock)
        total_c = knat.parse_bank_balance_lines(
            ["You carry 999 gold coins.", "In the bank: 10 gold, 2 electrum, 5 silver."]
        )
        self.assertEqual(total_c, 1150)

        # TYPE_SKIP_CMDS filters 'type help'/'type practice'
        self.assertIn("help", TYPE_SKIP_CMDS)
        trigs = extract_special_triggers(["Type HELP for directions.", "Type PULL LEVER to open the gate."])
        self.assertEqual([t["command"] for t in trigs], ["pull lever"])

        # Night shop closure applies cooldown on gate without retry spam
        r_shop = self.db.upsert_room(555, "Night Bakery", "Knat", exits_raw="[west]", visited=True)
        self.db.update_character_vitals(room_key=r_shop, room_vnum=555, room_area="Knat", gold=100, total_copper=10000)
        self.db.upsert_consumable(
            item_key="scroll_heal_test",
            item_name="a scroll of healing",
            keyword="heal",
            item_type="scroll",
            role="healing",
            source_type="shop",
            source_room_key=r_shop,
            price=10,
            count=0,
            identified=True,
            needs_verification=False,
        )
        gate = CommandGate(
            self.db,
            lambda c: asyncio.sleep(0, result=["Come back later, we are closed for the night."] if c.startswith("buy") else ["Ok."]),
            clock=self.clock,
        )
        sup = SuppliesManager(self.db, gate, wall_clock=self.utc_clock)
        asyncio.run(sup.restock_supplies())
        self.assertTrue(gate.is_on_cooldown(f"supplies:shop_shut:{r_shop}".lower()))

    # 8. Survival: fever TTL, stun hold, eat_blind, tend_mind, retry_fumble & underwater scroll recall
    def test_08_survival_fever_ttl_stun_eat_blind_tend_mind_fumble_and_underwater_recall(self) -> None:
        sent: list[str] = []

        async def transport(cmd: str) -> list[str]:
            sent.append(cmd)
            if cmd == "eat apple":
                return ["You do not have that."]
            if cmd == "get apple pack":
                return ["There isn't one in there."]
            if cmd == "eat pear":
                return ["You do not have that."]
            if cmd == "get pear pack":
                return ["There isn't one in there."]
            if cmd == "eat bread":
                return ["You eat a crust of bread."]
            if cmd == "wield dagger":
                if sent.count("wield dagger") == 1:
                    return ["You pick your nose instead."]
                return ["You wield a sharp dagger."]
            if cmd == "score":
                self.db.update_character_vitals(mental_state=5)
                return ["Score ok."]
            if cmd == "recite recall":
                self.db.update_character_vitals(room_key="1::Temple::Knat", room_vnum=1, room_area="Knat")
                return ["Temple of Knat", "[Exits: south]", "Area: Knat"]
            return ["Ok."]

        gate = CommandGate(self.db, transport, clock=self.clock)
        surv = SurvivalPlanner(self.db, gate, clock=self.clock, wall_clock=self.utc_clock)
        readiness = AreaReadinessManager(self.db, bosses=BossEngine(self.db, gate, surv))
        surv.area_readiness = readiness

        # Fever TTL expiry
        asyncio.run(surv.handle_sleep_hazard_line("You are too feverish to sleep."))
        self.assertTrue(surv._is_sleep_blocked_by_fever())
        self.utc_clock.advance(FEVER_TTL_SEC + 1.0)
        self.assertFalse(surv._is_sleep_blocked_by_fever())

        # Stun hold blocks rest_or_sleep_safe during 12s window
        self.db.set_kv("stun_hold_until_utc", self.utc_clock() + 12.0)
        rs_stun = asyncio.run(surv.rest_or_sleep_safe(prefer_sleep=True))
        self.assertTrue(rs_stun["stun_blocked"])
        self.utc_clock.advance(13.0)

        # eat_blind tries foods, skips missing apple with 10m cooldown, succeeds on bread
        self.db.set_kv("carried_bag_contents", {"pack": {"bag_name": "pack", "bag_keyword": "pack", "items": []}})
        eb = asyncio.run(surv.eat_blind())
        self.assertTrue(eb.satisfied)
        self.assertEqual(eb.item_used, "bread")
        self.assertIn("apple", self.db.get_kv("blind_food_skip_until", {}))

        # retry_fumble recovers from fumble line
        rf = asyncio.run(surv.retry_fumble("wield dagger", cooldown_key="test:wield"))
        self.assertEqual(sent.count("wield dagger"), 2)
        self.assertIn("wield a sharp dagger", "\n".join(rf.lines))

        # tend_mind skips if race_trouble active + positive alignment; runs cleanly when race_trouble cleared
        self.db.upsert_room(1, "Temple", "Knat", exits_raw="[south]", visited=True)
        self.db.conn.execute("UPDATE rooms SET is_quest_hub = 1 WHERE room_key = '1::Temple::Knat'")
        self.db.conn.commit()
        self.db.update_character_vitals(room_key="1::Temple::Knat", room_vnum=1, room_area="Knat", mental_state=35, alignment=250)
        self.db.set_kv("race_trouble_until", self.utc_clock() + 600.0)
        tm_skip = asyncio.run(surv.tend_mind())
        self.assertFalse(tm_skip["tended"])
        self.assertEqual(tm_skip["reason"], "race_trouble_active_positive_align")

        self.db.set_kv("race_trouble_until", None)
        tm_ok = asyncio.run(surv.tend_mind())
        self.assertTrue(tm_ok["tended"])
        self.assertTrue(tm_ok["recovered"])

        # Underwater recall prioritizes scroll/book over plain recall & logs escape to area_readiness
        self.db.upsert_room(900, "Sunken Reef", "Abyssal Sea", exits_raw="[up]", visited=True)
        self.db.upsert_area("Abyssal Sea", "")
        self.db.update_character_vitals(room_key="900::Sunken Reef::Abyssal Sea", room_vnum=900, room_area="Abyssal Sea")

        class _FakeSupplies:
            def has_verified_recall_book(self):
                return "recall"

            async def use_recall_book(self):
                lines = await transport("recite recall")
                return {"used": True, "command": "recite recall", "lines": lines, "dropped": False}

        surv.supplies = _FakeSupplies()
        u_rec = asyncio.run(surv.attempt_recall_escape(underwater=True))
        self.assertTrue(u_rec["recalled"])
        self.assertTrue(u_rec.get("underwater_priority"))
        self.assertEqual(u_rec["method"], "recall_book")

    # 9. Hunting: clock bugfix, rep.reasons bugfix, merchant exclude, killtrack FIFO ring & 1h consider TTL
    def test_09_hunting_clock_pursuit_merchant_killtrack_and_consider_ttl(self) -> None:
        r1 = self.db.upsert_room(10, "Crossroads", "Shire", exits_raw="[east]", visited=True)
        r2 = self.db.upsert_room(11, "Dark Edge", "HazardZone", exits_raw="[west]", visited=True)
        self.db.upsert_area("HazardZone", "", rec_min_level=50, rec_max_level=60)
        self.db.update_area_safety("HazardZone", safety="danger", safe_min_level=50)
        self.db.upsert_room_exit(r1, "east", r2, verified=True)
        self.db.update_character_vitals(room_key=r1, room_vnum=10, room_area="Shire", hp_cur=250, hp_max=250, level=20)

        gate = CommandGate(self.db, lambda _c: asyncio.sleep(0, result=[]), clock=self.clock)
        surv = SurvivalPlanner(self.db, gate, clock=self.clock, wall_clock=self.utc_clock)
        readiness = AreaReadinessManager(self.db, bosses=BossEngine(self.db, gate, surv))
        hunting = HuntingManager(
            self.db,
            gate,
            area_readiness=readiness,
            wall_clock=self.utc_clock,
        )

        # mark_room_unreachable must use gate monotonic clock (self.clock), not wall epoch
        hunting.mark_room_unreachable(r2, cooldown_sec=180.0)
        self.assertTrue(hunting.is_room_temporarily_unreachable(r2))
        self.clock.advance(181.0)
        self.assertFalse(hunting.is_room_temporarily_unreachable(r2))

        # pursue_fleeing_target handles AreaReadinessReport.reasons cleanly (fixed rep.reason AttributeError)
        purs = asyncio.run(hunting.pursue_fleeing_target("goblin scout", "east"))
        self.assertFalse(purs["pursued"])
        self.assertIn("destination_area_unsafe:", purs["reason"])

        # Cartobot's pursuit gate requires known HP and >=70%; missing max HP is not a pass.
        purs_unknown_hp = asyncio.run(
            hunting.pursue_fleeing_target(
                "goblin scout", "east",
                player_state={"level": 20, "room_key": r1, "hp_cur": 250, "hp_max": None},
            )
        )
        self.assertFalse(purs_unknown_hp["pursued"])
        self.assertEqual(purs_unknown_hp["reason"], "hp_telemetry_unknown")

        crowd = hunting._has_dangerous_room_bystander(
            ["rat"] * 5, {"level": 20, "hp_cur": None, "hp_max": None}, room_key=r1
        )
        self.assertEqual(crowd, "overcrowded_room:5_mobs")

        # Harmless merchant exclusion
        excl, why = hunting.is_excluded_mob("A traveling merchant walks along.", {"level": 20, "room_key": r1})
        self.assertTrue(excl)
        self.assertEqual(why, "harmless_merchant")

        # SMAUG pcdata->killed FIFO ring size & exhaustion (>=16) vs no permanent noxp conflation
        self.assertEqual(hunting.compute_killtrack_size(1), 2)
        self.assertEqual(hunting.compute_killtrack_size(40), 10)
        self.assertEqual(hunting.compute_killtrack_size(50), 13)
        self.db.update_character_vitals(level=50)
        for _ in range(16):
            hunting.record_kill_in_ring("forest rabbit", level=50, xp_gained=10)
        self.assertTrue(hunting.is_mob_killtrack_exhausted("forest rabbit"))
        self.assertFalse(self.db.is_mob_zero_xp("forest rabbit", 50))
        excl_kt, why_kt = hunting.is_excluded_mob("a forest rabbit", {"level": 50, "room_key": r1})
        self.assertTrue(excl_kt)
        self.assertEqual(why_kt, "killtrack_repeat_exhausted")

        # 1h (3600s) stale consider detection
        self.db.upsert_mob("Cave troll", mob_level=30)
        hunting.record_consider_timestamp("Cave troll", now_utc=self.utc_clock())
        self.assertFalse(hunting.is_consider_stale("Cave troll"))
        self.utc_clock.advance(3601.0)
        self.assertTrue(hunting.is_consider_stale("Cave troll"))
        self.assertIn("Cave troll", hunting.recheck_outleveled_targets(20)["recheck_eligible"])

    # 10. Skills: pummel vs kick, wielded weapon first in queue, frenzy/warcry cooldowns
    def test_10_skills_pummel_vs_kick_weapon_first_and_warcry_cooldowns(self) -> None:
        self.db.upsert_skill("Warrior", "Skill", 10, "bash", 95)
        self.db.upsert_skill("Warrior", "Skill", 5, "swords", 95)
        self.db.upsert_skill("Warrior", "Skill", 1, "kick", 95)
        self.db.upsert_skill("Warrior", "Skill", 30, "pummel", 95)
        self.db.upsert_skill("Warrior", "Skill", 15, "warcry", 95)
        self.db.upsert_character_skill(char_name="Kaelen", class_name="Warrior", skill_type="Skill", skill_name="warcry", unlocked_level=15, current_pct=80, adept_pct=95, category="combat")
        self.db.upsert_character_skill(char_name="Kaelen", class_name="Warrior", skill_type="Skill", skill_name="kick", unlocked_level=1, current_pct=80, adept_pct=95, category="combat")
        self.db.upsert_character_skill(char_name="Kaelen", class_name="Warrior", skill_type="Skill", skill_name="pummel", unlocked_level=30, current_pct=80, adept_pct=95, category="combat")
        self.db.set_kv("equipped_weapon_type", "sword")

        sent: list[str] = []

        async def transport(cmd: str) -> list[str]:
            sent.append(cmd)
            if cmd == "warcry":
                return ["Your adrenaline is charged!"]
            return ["Ok."]

        gate = CommandGate(self.db, transport, clock=self.clock)
        surv = SurvivalPlanner(self.db, gate, clock=self.clock, wall_clock=self.utc_clock)
        skills = SkillsManager(self.db, gate, survival=surv, wall_clock=self.utc_clock)

        self.assertEqual(skills.choose_melee_tactical_skill(35, {"kick", "pummel"}), "pummel")
        self.assertEqual(skills.choose_melee_tactical_skill(55, {"kick", "pummel"}), "kick")
        self.assertAlmostEqual(skills.get_tactical_practice_weight("pummel", 55, {"kick", "pummel"}), 0.33, places=2)

        untrained = skills.get_untrained_unlocked_skills(class_name="Warrior", level=55, char_name="Kaelen")
        self.assertEqual(untrained[0]["name"].lower(), "swords")

        w1 = asyncio.run(skills.use_frenzy_warcry())
        self.assertTrue(w1["activated"])
        self.assertEqual(w1["cooldown_sec"], 1200.0)
        w2 = asyncio.run(skills.use_frenzy_warcry())
        self.assertFalse(w2["activated"])
        self.assertEqual(w2["reason"], "cooldown_active")

    # 11. Learning: race_trouble align-lowering target preference
    def test_11_learning_race_trouble_align_lowering_targets(self) -> None:
        self.db.upsert_area("Meadow", "", rec_min_level=5, rec_max_level=30)
        self.db.record_kill("A gentle sprite", "1::Meadow::Meadow", 1, "Meadow", xp_gained=100, time_to_kill_sec=5.0, mob_alignment="good")
        self.db.record_kill("A dark imp", "1::Meadow::Meadow", 1, "Meadow", xp_gained=110, time_to_kill_sec=5.0, mob_alignment="evil")
        self.db.update_character_vitals(alignment=300, level=20)
        self.db.set_kv("race_trouble_until", self.utc_clock() + 900.0)

        le = LearningEngine(
            self.db,
            report_path=Path(self.tmp.name) / "prog.txt",
            knowledge_report_path=Path(self.tmp.name) / "know.txt",
            clock=self.utc_clock,
        )
        al = le.rank_align_lowering_targets(player_level=20)
        self.assertEqual(len(al), 1)
        self.assertEqual(al[0]["mob_name"], "A gentle sprite")
        ranked = le.rank_targets_by_xp_per_minute(player_level=20)
        self.assertEqual(ranked[0]["mob_name"], "A gentle sprite")

    # 12. Live Brain + Orchestrator wiring + #botstop halt
    def test_12_live_brain_and_orchestrator_wiring(self) -> None:
        cfg = self._isolated_cfg("live_wire.db")
        brain = BotBrain(cfg)
        try:
            self.assertIs(brain.combat.area_readiness, brain.area_readiness)
            self.assertIs(brain.survival.area_readiness, brain.area_readiness)

            # Incoming lines set KVs; level_up / death clears fever
            brain.on_incoming_line("You are too feverish to sleep.", "You are too feverish to sleep.")
            self.assertTrue(brain.db.get_kv("sleep_blocked_by_fever"))
            brain.on_incoming_line("You raise a level!!", "You raise a level!!")
            self.assertFalse(brain.db.get_kv("sleep_blocked_by_fever"))

            brain.on_incoming_line("The flash leaves you stunned!", "The flash leaves you stunned!")
            self.assertIsNotNone(brain.db.get_kv("stun_hold_until_utc"))
            brain.db.set_kv("stun_hold_until_utc", None)

            # Orchestrator executes Limbo #2 escape in step_once()
            r_limbo = brain.db.upsert_room(2, "Limbo", "Limbo", exits_raw="[none]", visited=True)
            r_myr = brain.db.upsert_room(300, "Myrlith Square", "Myrlith", exits_raw="[north]", visited=True)
            brain.db.update_character_vitals(
                char_name="Kaelen",
                class_name="Warrior",
                level=20,
                hp_cur=250,
                hp_max=250,
                mv_cur=100,
                mv_max=100,
                room_key=r_limbo,
                room_vnum=2,
                room_area="Limbo",
                position="sleeping",
            )
            sent: list[str] = []

            async def transport(cmd: str) -> list[str]:
                sent.append(cmd)
                if cmd == "myrlith":
                    brain.db.update_character_vitals(room_key=r_myr, room_vnum=300, room_area="Myrlith", position="standing")
                    return ["Myrlith Square", "Area: Myrlith", "[Exits: north]"]
                if cmd == "look":
                    cur = brain.db.get_character_state().get("room_vnum")
                    if cur == 2:
                        return ["Limbo", "Void.", "[Exits: none]"]
                    return ["Myrlith Square", "Square.", "[Exits: north]"]
                return ["Ok."]

            brain.gate._transport_send = transport
            brain.login.state = LoginState.LOGGED_IN
            brain.kill_switch_active = False
            brain.orchestrator.start("#botstart")
            asyncio.run(brain.orchestrator.step_once())
            self.assertIn("myrlith", sent)
            self.assertEqual(brain.db.get_character_state()["room_key"], r_myr)

            # #botstop halts orchestrator cleanly
            brain.orchestrator.stop("#botstop", kill_switch=True)
            res_stop = asyncio.run(brain.orchestrator.step_once())
            self.assertFalse(res_stop["executed"])
            self.assertEqual(res_stop["reason"], "stopped")
        finally:
            brain.db.close()


if __name__ == "__main__":
    unittest.main()
