"""Comprehensive verification suite for Cartobot-derived capabilities integrated into dod_bot_pkg."""

from __future__ import annotations

import asyncio
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from dod_bot_pkg.area_readiness import AreaReadinessManager
from dod_bot_pkg.bosses import BossEngine, compute_historical_kill_level
from dod_bot_pkg.combat import CombatEngine
from dod_bot_pkg.command_gate import CommandGate
from dod_bot_pkg.config import BotConfig
from dod_bot_pkg.db import BotDatabase
from dod_bot_pkg.equipment import EquipmentManager
from dod_bot_pkg.hunting import HuntingManager
from dod_bot_pkg.ladder import KnatSurveyManager, plan_coin_conversion
from dod_bot_pkg.learning import LearningEngine
from dod_bot_pkg.mapper import WorldMapper, find_shortest_path
from dod_bot_pkg.orchestrator import BotOrchestrator
from dod_bot_pkg.supplies import SuppliesManager, normalize_currency_to_copper
from dod_bot_pkg.survival import SurvivalPlanner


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


class TestCartobotCapabilities(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "test_dod.db"
        self.clock = FakeClock()
        self.utc_clock = FakeUtcClock()
        self.db = BotDatabase(self.db_path, wall_clock=self.utc_clock)
        self.db.update_character_vitals(
            char_name="Loriska",
            class_name="Warrior",
            race="Human",
            level=10,
            hp_cur=150,
            hp_max=150,
            resource_type="mana",
            resource_cur=100,
            resource_max=100,
            mv_cur=100,
            mv_max=100,
            alignment=400,
            gold=200,
            total_copper=20000,
        )

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    # 1. Score parsing & coin normalization
    def test_01_score_parsing_hitroll_damroll_deity_favor_and_coins(self) -> None:
        async def transport(_cmd: str) -> list[str]:
            return ["Ok."]

        gate = CommandGate(self.db, transport, clock=self.clock)
        sup = SuppliesManager(self.db, gate, wall_clock=self.utc_clock)
        parsed = sup.parse_score_stats(
            [
                "Score for Loriska the Warrior, level 12",
                "Hitroll: +7   Damroll: +9   Armor: 15",
                "Deity: Solinar   Favor: 85   Alignment: 650",
                "Platinum: 1   Gold: 23   Silver: 4   Copper: 5",
            ]
        )
        self.assertEqual(parsed["hitroll"], 7)
        self.assertEqual(parsed["damroll"], 9)
        self.assertEqual(parsed["deity"], "Solinar")
        self.assertEqual(parsed["favor"], 85)
        self.assertEqual(parsed["total_copper"], 2845)
        st = self.db.get_character_state()
        self.assertEqual(st["hitroll"], 7)
        self.assertEqual(st["damroll"], 9)
        self.assertEqual(st["deity"], "Solinar")
        self.assertEqual(st["favor"], 85)
        self.assertEqual(normalize_currency_to_copper(2, "platinum"), 1000)
        self.assertEqual(normalize_currency_to_copper(3, "gold"), 300)
        self.assertEqual(normalize_currency_to_copper(4, "silver"), 40)
        self.assertEqual(normalize_currency_to_copper(5, "copper"), 5)

    # 2. Area safety, danger quarantine, unknown blocking & hub protection
    def test_02_area_safety_quarantine_unknown_blocking_and_hub_protection(self) -> None:
        self.db.upsert_room(10, "Town Square", "Knat", exits_raw="[north east]", visited=True)
        self.db.conn.execute("UPDATE rooms SET is_hub_room = 1 WHERE room_key = ?", ("10::Town Square::Knat",))
        self.db.conn.commit()
        self.db.upsert_room(11, "Dangerous Pit", "Abyss", exits_raw="[south]", visited=True)
        self.db.upsert_room(12, "Adjacent Trail", "Abyss", exits_raw="[north south]", visited=True)
        self.db.upsert_area("Abyss", "", rec_min_level=30, rec_max_level=50)
        self.db.update_area_safety("Abyss", safety="danger", safe_min_level=35)
        ar_chk = self.db.get_area("Abyss")
        self.assertEqual(ar_chk["aggression_risk"], "high")
        self.assertEqual(int(ar_chk["rec_min_level"]), 35)

        gate = CommandGate(self.db, lambda _c: asyncio.sleep(0, result=[]), clock=self.clock)
        surv = SurvivalPlanner(self.db, gate, clock=self.clock, wall_clock=self.utc_clock)
        readiness = AreaReadinessManager(self.db, bosses=BossEngine(self.db, gate, surv))
        allowed, _, _ = readiness.can_enter_area("Abyss", char_level=10)
        self.assertFalse(allowed)

        # Dangerous destination blocked when avoid_dangerous=True
        self.db.upsert_room_exit("10::Town Square::Knat", "north", "12::Adjacent Trail::Abyss", verified=True)
        self.db.upsert_room_exit("12::Adjacent Trail::Abyss", "north", "11::Dangerous Pit::Abyss", verified=True)
        self.db.flag_room_dangerous("11::Dangerous Pit::Abyss", "death trap")
        self.assertIsNone(
            find_shortest_path(
                self.db,
                "10::Town Square::Knat",
                "11::Dangerous Pit::Abyss",
                avoid_dangerous=True,
                char_level=10,
                now_utc=self.utc_clock(),
            )
        )
        # Service hub is protected from quarantine
        self.assertFalse(self.db.quarantine_room("10::Town Square::Knat", reason="test", now_utc=self.utc_clock()))
        self.assertFalse(self.db.is_room_quarantined("10::Town Square::Knat", now_utc=self.utc_clock()))

    # 3. norecall step-out escape, escape=True loose reverse & flood-fill frontier
    def test_03_norecall_step_out_escape_loose_reverse_and_flood_fill(self) -> None:
        r_trap = self.db.upsert_room(500, "Anti-Magic Vault", "Norecall Crypt", exits_raw="[east]", visited=True)
        r_outside = self.db.upsert_room(501, "Sunlit Meadow", "Knat Outskirts", exits_raw="[west]", visited=True)
        self.db.upsert_area("Norecall Crypt", "")
        self.db.upsert_area("Knat Outskirts", "")
        self.db.upsert_room_exit(r_trap, "east", r_outside, verified=True)
        self.db.upsert_room_exit(r_trap, "north", None, verified=False)  # unvisited frontier
        self.db.update_character_vitals(room_key=r_trap, room_vnum=500, room_area="Norecall Crypt")

        # Loose reverse pathfinding from r_outside back via escape=True
        rev_path = find_shortest_path(self.db, r_outside, r_trap, allow_loose_reverse=True, escape=True)
        self.assertEqual(rev_path, [("west", r_trap)])

        async def transport(cmd: str) -> list[str]:
            cur = self.db.get_character_state().get("room_key")
            if cmd == "recall":
                if cur == r_trap:
                    return ["Nothing seems to happen."]
                return ["Temple of Knat", "[Exits: south]", "Area: Knat"]
            if cmd == "east" and cur == r_trap:
                self.db.update_character_vitals(room_key=r_outside, room_vnum=501, room_area="Knat Outskirts")
                return ["Sunlit Meadow", "Area: Knat Outskirts", "[Exits: west]"]
            return ["Ok."]

        gate = CommandGate(self.db, transport, clock=self.clock)
        surv = SurvivalPlanner(self.db, gate, clock=self.clock, wall_clock=self.utc_clock)
        mapper = WorldMapper(self.db, gate, clock=self.clock, wall_clock=self.utc_clock)
        mapper.current_room_key = r_trap

        # Flood-fill frontier finds unvisited exit from r_outside
        self.db.upsert_room_exit(r_outside, "west", r_trap, verified=True)
        self.db.upsert_room_exit(r_outside, "south", None, verified=False)
        ff = mapper.find_flood_fill_frontier(r_outside)
        self.assertIsNotNone(ff)

        res = asyncio.run(surv.attempt_recall_escape(mapper=mapper))
        self.assertTrue(res["recalled"])
        self.assertTrue(res.get("norecall_detected"))
        self.assertGreaterEqual(int(res.get("stepped_out_steps") or 0), 1)
        arow = self.db.get_area("Norecall Crypt")
        self.assertEqual(arow["recall_policy"], "restricted")

    # 4. Climb slip + fly bypass, 2-step walked-exit lag guard & silent exit refusal
    def test_04_climb_slip_fly_bypass_lag_guard_and_silent_refusal(self) -> None:
        r1 = self.db.upsert_room(600, "Cliff Base", "Mountain", exits_raw="[up]", visited=True)
        r2 = self.db.upsert_room(601, "Cliff Ledge", "Mountain", exits_raw="[down]", visited=True)
        self.db.upsert_room_exit(r1, "up", r2, verified=True)
        self.db.update_character_vitals(room_key=r1, room_vnum=600, room_area="Mountain")

        # Mark climb slip and verify pathfinder requires climb/fly or allows bypass when flying
        self.db.mark_exit_climb_or_fly(r1, "up", climb_skill=True)
        self.assertIsNone(find_shortest_path(self.db, r1, r2, can_climb=False, is_flying=False))
        self.assertIsNotNone(find_shortest_path(self.db, r1, r2, can_climb=False, is_flying=True))

        # 2-step walked-exit lag guard: 1 mismatch records pending_mismatch without instant overwrite
        self.db.upsert_room_exit(r1, "east", r2, verified=True)
        w0 = self.db.record_exit_walked(r1, "east", r2)
        self.assertEqual(int(w0["walked_count"]), 1)
        w1 = self.db.record_exit_walked(r1, "east", "999::Elsewhere::Mountain")
        self.assertFalse(w1.get("rewired"))
        self.assertTrue(w1.get("pending_mismatch"))
        self.assertEqual(int(w1.get("confirm_count") or 0), 1)
        w2 = self.db.record_exit_walked(r1, "east", "999::Elsewhere::Mountain")
        self.assertTrue(w2.get("rewired"))
        self.assertFalse(w2.get("pending_mismatch"))

        # Silent exit refusal after 3 consecutive silent failures
        out = {}
        for _ in range(3):
            out = self.db.record_silent_exit_refusal(r1, "north", max_silent_refusals=3)
        self.assertTrue(out["blocked"])

    # 5. Reused-vnum room_key isolation
    def test_05_reused_vnum_room_key_isolation(self) -> None:
        k1 = self.db.upsert_room(1716, "Underground Hideout", "Hobgoblin Keep", exits_raw="[up]", visited=True)
        k2 = self.db.upsert_room(1716, "Dark Cellar", "Temple of Knat", exits_raw="[south]", visited=True)
        self.assertNotEqual(k1, k2)
        self.assertEqual(k1, "1716::Underground Hideout::Hobgoblin Keep")
        self.assertEqual(k2, "1716::Dark Cellar::Temple of Knat")
        self.assertEqual(self.db.get_room(k1)["title"], "Underground Hideout")
        self.assertEqual(self.db.get_room(k2)["title"], "Dark Cellar")

    # 6. Historical kill_level, weak-gear handicap, maul quarantine, pursuit, outleveled recheck & profitability
    def test_06_historical_kill_level_maul_pursuit_outleveled_and_profitability(self) -> None:
        hk = compute_historical_kill_level(10, wins=0, flees=1, deaths=1, hitroll=2, weapon_ratio=0.5)
        self.assertGreater(hk, 10)

        # Weak gear handicap raises effective danger when hitroll < 5
        self.db.update_character_vitals(level=10, hitroll=2, damroll=1)
        self.db.upsert_mob("Cave Bear", consider_text="You could kill it!", mob_level=10)

        r_hub = self.db.upsert_room(1, "Recall Shrine", "Knat", exits_raw="[north]", visited=True)
        self.db.conn.execute("UPDATE rooms SET is_hub_room = 1 WHERE room_key = ?", (r_hub,))
        self.db.conn.commit()
        r_a = self.db.upsert_room(20, "Spider Den", "Woods", exits_raw="[south east]", visited=True)
        r_b = self.db.upsert_room(21, "Webbed Path", "Woods", exits_raw="[west north]", visited=True)
        r_c = self.db.upsert_room(22, "Deep Hollow", "Woods", exits_raw="[south]", visited=True)
        self.db.upsert_room_exit(r_a, "south", r_hub, verified=True)
        self.db.upsert_room_exit(r_a, "east", r_b, verified=True)
        self.db.upsert_room_exit(r_b, "north", r_c, verified=True)
        self.db.update_character_vitals(room_key=r_a, room_vnum=20, room_area="Woods", hp_cur=150, hp_max=150)

        async def transport(cmd: str) -> list[str]:
            if cmd == "east":
                self.db.update_character_vitals(room_key=r_b, room_vnum=21, room_area="Woods")
                return ["Webbed Path", "[Exits: west north]", "Area: Woods"]
            if cmd == "look":
                return ["Webbed Path", "[Exits: west north]", "Area: Woods", "An injured goblin is here."]
            return ["Ok."]

        gate = CommandGate(self.db, transport, clock=self.clock)
        surv = SurvivalPlanner(self.db, gate, clock=self.clock, wall_clock=self.utc_clock)
        bosses = BossEngine(self.db, gate, surv, clock=self.clock, wall_clock=self.utc_clock)
        handicap_info = bosses.compute_weak_gear_handicap(state={"level": 10, "hitroll": 2, "damroll": 1})
        handicap = int(handicap_info["handicap"])
        self.assertGreater(handicap, 0)
        danger = bosses.compute_mob_danger("Cave Bear")
        self.assertEqual(danger.weak_gear_handicap, handicap)

        combat = CombatEngine(self.db, gate, surv, bosses=bosses, clock=self.clock, wall_clock=self.utc_clock)
        maul_res = combat.handle_maul_event(room_key=r_a, mob_name="Cave Bear", damage=60, hp_max=150)
        self.assertTrue(maul_res["triggered"])
        self.assertIn(r_a, maul_res["quarantined_rooms"])
        self.assertIn(r_b, maul_res["quarantined_rooms"])
        self.assertIn(r_c, maul_res["quarantined_rooms"])
        self.assertIn(r_hub, maul_res["skipped_hubs"])
        self.assertFalse(self.db.is_room_quarantined(r_hub, now_utc=self.utc_clock()))
        self.assertTrue(combat.should_flee()[0])

        # Pursuit of fleeing target onto safe exit (after moving to clean room)
        r_safe1 = self.db.upsert_room(30, "Clearing", "Meadow", exits_raw="[east]", visited=True)
        r_safe2 = self.db.upsert_room(31, "Stream Bank", "Meadow", exits_raw="[west]", visited=True)
        self.db.upsert_room_exit(r_safe1, "east", r_safe2, verified=True)
        self.db.update_character_vitals(room_key=r_safe1, room_vnum=30, room_area="Meadow", hp_cur=140, hp_max=150)
        hunting = HuntingManager(self.db, gate, combat=combat, wall_clock=self.utc_clock)
        pursue_res = asyncio.run(hunting.pursue_fleeing_target("an injured goblin", "east"))
        self.assertTrue(pursue_res["pursued"])
        self.assertEqual(pursue_res["to_room_key"], r_safe2)

        # Outleveled target recheck unlocks fled targets after leveling up
        self.db.upsert_mob("Tough Orc", mob_level=10)
        self.db.update_mob_combat_history("Tough Orc", flees_delta=1, now_utc=self.utc_clock())
        self.db.set_kv("flee_avoid_mobs", {"tough orc": {"room_key": r_safe1, "char_level": 10}})
        rechk = hunting.recheck_outleveled_targets(12)
        self.assertIn("tough orc", [m.lower() for m in rechk["unlocked_flee_avoids"]])

        # Area profitability, worn_out cooldown & mainland stay hysteresis
        learning = LearningEngine(
            self.db,
            report_path=Path(self.tmp.name) / "progress_report.txt",
            knowledge_report_path=Path(self.tmp.name) / "knowledge_report.txt",
            clock=self.utc_clock,
        )
        self.db.upsert_area("Meadow", "", rec_min_level=5, rec_max_level=15)
        self.db.upsert_area("Other Valley", "", rec_min_level=5, rec_max_level=15)
        self.db.upsert_zone_metrics(
            area="Meadow",
            kills=10,
            deaths=0,
            total_xp=2000,
            total_time_sec=3600.0,
            total_resource_used=0,
            waste_events=0,
            xp_per_hour=2000.0,
            recent_xp_per_hour=2000.0,
            trend=0.0,
        )
        self.db.upsert_zone_metrics(
            area="Other Valley",
            kills=10,
            deaths=0,
            total_xp=2200,
            total_time_sec=3600.0,
            total_resource_used=0,
            waste_events=0,
            xp_per_hour=2200.0,
            recent_xp_per_hour=2200.0,
            trend=0.0,
        )
        prof = learning.compute_area_profitability()
        self.assertIn("Meadow", prof)
        # Slight edge (+200) does not overcome mainland hysteresis while staying in Meadow
        z_stay = learning.choose_best_zone(current_area="Meadow", player_level=10)
        self.assertFalse(z_stay.should_switch)
        self.assertEqual(self.db.get_kv("recommended_hunting_area"), "Meadow")
        # Marking Meadow worn_out switches cleanly to Other Valley
        learning.mark_area_worn_out("Meadow", cooldown_sec=600.0)
        self.assertTrue(learning.is_area_worn_out("Meadow"))
        z_switch = learning.choose_best_zone(current_area="Meadow", player_level=10)
        self.assertTrue(z_switch.should_switch)
        self.assertEqual(z_switch.recommended_area, "Other Valley")

    # 7. Gates, Type <CMD>, Portals, Ships & Fares
    def test_07_gates_type_cmd_portals_ships_and_fares(self) -> None:
        r_dock = self.db.upsert_room(
            700,
            "Harbor Pier",
            "Seaport",
            description="A stone quay stands here. Type BOARD to ride the ferry.",
            exits_raw="[north]",
            visited=True,
        )
        r_isle = self.db.upsert_room(701, "Island Dock", "Emerald Isle", exits_raw="[south]", visited=True)
        r_gate = self.db.upsert_room(702, "Iron Gatehouse", "Seaport", exits_raw="[east]", visited=True)
        self.db.upsert_room_exit(r_dock, "north", r_gate, verified=True)
        self.db.upsert_room_exit(r_gate, "east", None, verified=False)
        self.db.update_character_vitals(room_key=r_dock, room_vnum=700, room_area="Seaport", gold=1, total_copper=50)

        dock_polls = 0
        at_room = "dock"

        async def transport(cmd: str) -> list[str]:
            nonlocal dock_polls, at_room
            if cmd == "board":
                at_room = "sea"
                return ["You step onto the ferry.", "In just a second it sets sail..."]
            if cmd == "look":
                if at_room == "sea":
                    dock_polls += 1
                    if dock_polls >= 2:
                        at_room = "isle"
                        self.db.update_character_vitals(room_key=r_isle, room_vnum=701, room_area="Emerald Isle")
                        return ["Island Dock", "Area: Emerald Isle", "[Exits: south]", "We have docked at Emerald Isle."]
                    return ["Open Sea", "[Exits: none]", "Waves crash around the hull."]
                if at_room == "gate":
                    return ["Iron Gatehouse", "Area: Seaport", "[Exits: east]"]
                if at_room == "isle":
                    return ["Island Dock", "Area: Emerald Isle", "[Exits: south]"]
                return ["Harbor Pier", "Area: Seaport", "[Exits: north]"]
            if cmd == "enter portal":
                at_room = "gate"
                self.db.update_character_vitals(room_key=r_gate, room_vnum=702, room_area="Seaport")
                return ["Iron Gatehouse", "Area: Seaport", "[Exits: east]"]
            if cmd == "pull lever":
                at_room = "dock"
                self.db.update_character_vitals(room_key=r_dock, room_vnum=700, room_area="Seaport")
                return ["Harbor Pier", "Area: Seaport", "[Exits: north]"]
            return ["Ok."]

        gate = CommandGate(self.db, transport, clock=self.clock)
        mapper = WorldMapper(self.db, gate, clock=self.clock, wall_clock=self.utc_clock)
        mapper.current_room_key = r_dock

        # Fare affordability blocks unaffordable ship
        res_poor = asyncio.run(
            mapper.board_transport({"room_key": r_dock, "transport_type": "ship", "board_command": "board", "fare_copper": 200})
        )
        self.assertFalse(res_poor["boarded"])
        self.assertEqual(res_poor["reason"], "insufficient_fare")

        # Affordable fare succeeds, waits for "We have docked", and blocks duplicate re-board within MIN_REBOARD_INTERVAL
        self.db.update_character_vitals(gold=10, total_copper=1000)
        res_ship = asyncio.run(
            mapper.board_transport(
                {"room_key": r_dock, "transport_type": "ship", "board_command": "board", "fare_copper": 200},
                wait_poll_delay_sec=0.0,
            )
        )
        self.assertTrue(res_ship["boarded"])
        self.assertTrue(res_ship["docked"])
        self.assertEqual(res_ship["room_key"], r_isle)

        mapper.current_room_key = r_dock
        self.db.update_character_vitals(room_key=r_dock, room_vnum=700, room_area="Seaport")
        res_dup = asyncio.run(
            mapper.board_transport({"room_key": r_dock, "transport_type": "ship", "board_command": "board", "fare_copper": 200})
        )
        self.assertFalse(res_dup["boarded"])
        self.assertEqual(res_dup["reason"], "duplicate_trip_blocked")

        # Portal & special command trigger
        res_port = asyncio.run(mapper.traverse_portal("enter portal"))
        self.assertTrue(res_port["traversed"])
        self.assertEqual(res_port["room_key"], r_gate)
        res_trig = asyncio.run(mapper.execute_room_special_trigger(trigger_cmd="pull lever"))
        self.assertTrue(res_trig["executed"])
        self.assertTrue(res_trig["moved"])

    # 8. Blind eat, bag lights, inventory desync guard, sleep hazards/fever, deity guard
    def test_08_blind_eat_bag_lights_desync_sleep_hazard_fever_and_deity_guard(self) -> None:
        sent: list[str] = []

        async def transport(cmd: str) -> list[str]:
            sent.append(cmd)
            if cmd == "inventory":
                return ["You are carrying(5/20): Nothing."]
            if cmd == "eat ration":
                return ["You eat a wayfarer ration."]
            if cmd == "get torch pack":
                return ["You get a wooden torch from a leather pack."]
            if cmd == "hold torch":
                return ["You hold a wooden torch."]
            if cmd == "sleep":
                return ["You are too feverish to sleep."]
            if cmd == "wake":
                return ["You wake and climb to your feet."]
            if cmd == "stand":
                return ["You are already standing."]
            if cmd == "rest":
                return ["You sit down and rest."]
            return ["Ok."]

        gate = CommandGate(self.db, transport, clock=self.clock)
        surv = SurvivalPlanner(self.db, gate, clock=self.clock, wall_clock=self.utc_clock)
        eq = EquipmentManager(self.db, gate, surv, clock=self.clock)

        # Inventory desync guard preserves prior snapshot when header N>0 says "Nothing."
        self.db.set_inventory_snapshot([{"name": "a wayfarer ration", "keyword": "ration"}])
        self.db.update_character_vitals(inventory_count=1)
        snap = eq.parse_inventory_output(["You are carrying(5/20): Nothing."])
        self.assertEqual(snap.carrying_count, 5)
        self.assertEqual(len(snap.items), 1)
        self.assertTrue(SurvivalPlanner.is_false_empty_inventory_sync(["You are carrying(5/20): Nothing."]))

        # Blind eating succeeds even when inventory output says "You can't see anything!"
        self.db.upsert_food_item("wayfarer ration", "ration", "test")
        eat_res = asyncio.run(
            surv.satisfy_hunger(
                inventory_lines=["You can't see anything!"],
                extra_eat_candidates=[("wayfarer ration", "ration")],
                allow_remote_resupply=False,
            )
        )
        self.assertTrue(eat_res.satisfied)
        self.assertIn("eat ration", sent)

        # Light from carried bag equips even in pitch black; spare light count tracked
        self.db.set_kv(
            "carried_bag_contents",
            {"pack": {"bag_name": "a leather pack", "bag_keyword": "pack", "items": [{"name": "a wooden torch", "keyword": "torch"}, {"name": "a spare brass lantern", "keyword": "lantern"}]}},
        )
        light_res = asyncio.run(surv.ensure_light_equipped(room_lines=["It is pitch black..."]))
        self.assertTrue(light_res["has_light"])
        self.assertEqual(light_res["action"], "equipped_from_bag")
        self.assertGreaterEqual(surv.count_spare_lights(), 1)

        # Fever sleep fallback to rest
        rs_res = asyncio.run(surv.rest_or_sleep_safe(prefer_sleep=True))
        self.assertTrue(rs_res["fever_fallback"])
        self.assertEqual(rs_res["command"], "rest")

        # Sleep hazard triggers wake + stand immediately
        self.db.update_character_vitals(position="sleeping")
        haz = asyncio.run(surv.handle_sleep_hazard_line("You choke as poison burns your veins!"))
        self.assertTrue(haz["hazard"])
        self.assertTrue(haz["woke"])
        self.assertIn("wake", sent)
        self.assertIn("stand", sent)

        # Deity alignment & negative favor guard
        self.db.update_character_vitals(deity="Solinar", favor=-10, alignment=400)
        dchk = surv.check_deity_alignment_guard()
        self.assertFalse(dchk["ok"])
        self.assertTrue(dchk["block_action"])

    # 9. Hitroll rollback, swap-loop blocker, N.keyword, multi-pass loot, re-gear plan
    def test_09_hitroll_rollback_swap_loop_nth_keyword_multipass_and_regear(self) -> None:
        self.db.update_character_vitals(hitroll=7, damroll=4, class_name="Warrior", level=10, gold=100, total_copper=10000)
        k_old = self.db.upsert_item(
            name="steel longsword",
            keywords="longsword sword",
            item_type="weapon",
            wear_location="wield",
            level=8,
            raw_identify_text="Object 'steel longsword' is type weapon.\nDamage is 10 to 14 (average 12).\nAffects hitroll by 3.\n",
            stats=[("Damage average", "12"), ("Affects hitroll", "3")],
        )
        k_new = self.db.upsert_item(
            name="heavy broadsword",
            keywords="broadsword sword",
            item_type="weapon",
            wear_location="wield",
            level=10,
            raw_identify_text="Object 'heavy broadsword' is type weapon.\nDamage is 18 to 22 (average 20).\nAffects hitroll by 4.\n",
            stats=[("Damage average", "20"), ("Affects hitroll", "4")],
        )
        self.db.upsert_equipped_gear(slot="wield", item_key=k_old, item_name="steel longsword", keyword="longsword", score=30.0)

        sent: list[str] = []

        async def transport(cmd: str) -> list[str]:
            sent.append(cmd)
            if cmd == "wield broadsword":
                return ["You wield heavy broadsword."]
            if cmd == "score":
                return ["Hitroll: +4   Damroll: +4"]  # dropped from 7 -> 4
            if cmd == "examine corpse":
                return [
                    "Corpse contains:",
                    "     a brass key",
                    "     a healing potion",
                    "     a rusty dagger",
                ]
            if cmd.startswith("get "):
                return ["You get an item from corpse."]
            return ["Ok."]

        gate = CommandGate(self.db, transport, clock=self.clock)
        surv = SurvivalPlanner(self.db, gate, clock=self.clock)
        eq = EquipmentManager(self.db, gate, surv, clock=self.clock)

        rb_res = asyncio.run(eq.equip_if_upgrade("broadsword", k_new, verify_score=True))
        self.assertFalse(rb_res["equipped"])
        self.assertTrue(rb_res.get("rolled_back"))
        self.assertIn("remove broadsword", sent)
        self.assertIn("wield longsword", sent)

        # Swap-loop blocker refuses re-trying rolled-back swap
        blocked_res = asyncio.run(eq.equip_if_upgrade("broadsword", k_new))
        self.assertFalse(blocked_res["equipped"])
        self.assertEqual(blocked_res["reason"], "swap_loop_blocked")

        # N.keyword disambiguation
        targets = eq.find_duplicate_keyword_targets(["an iron ring", "a gold ring", "a leather helm"])
        self.assertEqual([t["target"] for t in targets], ["ring", "2.ring", "helm"])

        # Multi-pass corpse loot under tight carry cap (19/20) prioritizes key & potion first
        self.db.update_character_vitals(inventory_count=19, carrying_max=20)
        mp_res = asyncio.run(eq.loot_corpse_multipass(mob_name="bandit"))
        self.assertEqual(mp_res["mode"], "multipass")
        self.assertIn("a brass key", mp_res["looted"])
        self.assertEqual(len(mp_res["looted"]), 1)
        self.assertGreaterEqual(len(mp_res["skipped_full"]), 1)

        # Lost corpse re-gear plan prioritizes inv/bags/vault then affordable shop
        eq._delete_equipped_gear_slot("wield")
        self.db.set_inventory_snapshot([{"name": "steel longsword", "keyword": "longsword"}])
        regear = eq.plan_lost_corpse_regear()
        self.assertTrue(regear["needs_regear"])
        self.assertTrue(any(s["slot"] == "wield" and s["source"] == "inventory" for s in regear["steps"]))

    # 10. Multi-syntax bank fallbacks & coin upward conversion
    def test_10_bank_multi_syntax_fallbacks_and_coin_conversion(self) -> None:
        r_bank = self.db.upsert_room(800, "Royal Bank of Knat", "Knat", exits_raw="[south]", visited=True)
        self.db.upsert_knat_entity(
            entity_key="bank:royal",
            name="Royal Banker",
            role="bank",
            room_key=r_bank,
            room_vnum=800,
            is_mobile=False,
        )
        self.db.upsert_help_topic("BANK", 0, ["BANK", "DEPOSIT", "WITHDRAW", "BALANCE"], "BANK DEPOSIT WITHDRAW BALANCE", "bank help", "balance, deposit, withdraw")
        self.db.update_character_vitals(room_key=r_bank, room_vnum=800, room_area="Knat", gold=300, total_copper=30000)

        async def transport(cmd: str) -> list[str]:
            if cmd == "deposit 200":
                return ["Deposit how much? Specify gold or coins."]
            if cmd == "deposit 200 gold":
                return ["You deposit 200 gold coins."]
            if cmd == "balance":
                return ["You have 200 gold in your bank account."]
            if cmd == "withdraw 50":
                return ["Huh? Syntax error."]
            if cmd == "withdraw 50 gold":
                return ["You withdraw 50 gold coins."]
            return ["Ok."]

        gate = CommandGate(self.db, transport, clock=self.clock)
        cfg = BotConfig(
            db_path=str(self.db_path),
            knat_report_path=str(Path(self.tmp.name) / "knat_report.txt"),
            knowledge_report_path=str(Path(self.tmp.name) / "knowledge_report.txt"),
        )
        knat = KnatSurveyManager(self.db, gate, config=cfg, clock=self.clock, wall_clock=self.utc_clock)

        dres = asyncio.run(knat.visit_knat_service("bank", action="deposit", amount=200))
        self.assertTrue(dres["ok"])
        self.assertEqual(dres["command"], "deposit 200 gold")

        bres = asyncio.run(knat.visit_knat_service("bank", action="balance"))
        self.assertTrue(bres["ok"])
        self.assertEqual(bres["bank_copper"], 20000)

        wres = asyncio.run(knat.visit_knat_service("bank", action="withdraw", amount=50))
        self.assertTrue(wres["ok"])
        self.assertEqual(wres["command"], "withdraw 50 gold")

        # Pure upward coin conversion conserves total copper value
        conv = plan_coin_conversion(platinum=0, gold=125, silver=35, copper=95)
        self.assertTrue(conv["needed"])
        self.assertTrue(conv["conserves_value"])
        self.assertEqual(conv["after"]["copper"], 55)
        self.assertGreater(conv["after"]["platinum"], 0)

    # 11. Restart persistence, #botstop abort, and orchestrator status diagnostics
    def test_11_restart_persistence_botstop_and_orchestrator_status(self) -> None:
        r_test = self.db.upsert_room(900, "Dark Tunnel", "Wilds", exits_raw="[north]", visited=True)
        self.db.quarantine_room(r_test, duration_sec=600.0, reason="persist_test", now_utc=self.utc_clock())
        self.db.record_gear_swap_history(slot="wield", old_item_key="a", new_item_key="b", outcome="rolled_back", now_utc=self.utc_clock())
        self.db.close()

        # Re-open DB and confirm state survived cleanly
        self.db = BotDatabase(self.db_path, wall_clock=self.utc_clock)
        self.assertTrue(self.db.is_room_quarantined(r_test, now_utc=self.utc_clock()))
        self.assertTrue(self.db.is_gear_swap_blocked_by_loop("wield", "a", "b", now_utc=self.utc_clock()))

        stopped = True
        gate = CommandGate(self.db, lambda _c: asyncio.sleep(0, result=[]), clock=self.clock, is_stopped=lambda: stopped)
        mapper = WorldMapper(self.db, gate, clock=self.clock, wall_clock=self.utc_clock)
        mapper.current_room_key = r_test
        board_stopped = asyncio.run(mapper.board_transport("board"))
        self.assertFalse(board_stopped["boarded"])
        self.assertEqual(board_stopped["reason"], "stopped")

        surv = SurvivalPlanner(self.db, gate, clock=self.clock)
        eq = EquipmentManager(self.db, gate, surv, clock=self.clock)
        combat = CombatEngine(self.db, gate, surv, clock=self.clock)
        orch = BotOrchestrator(
            db=self.db,
            gate=gate,
            survival=surv,
            combat=combat,
            skills=None,
            equipment=eq,
            mapper=mapper,
            catalogue=None,
            planner=None,
            clock=self.clock,
            is_stopped=lambda: stopped,
        )
        payload = orch.build_status_payload()
        self.assertIn("quarantined_rooms_count", payload)
        self.assertGreaterEqual(payload["quarantined_rooms_count"], 1)
        self.assertIn("recent_process_lessons", payload)
        self.assertTrue(payload["kill_switch"])


if __name__ == "__main__":
    unittest.main()
