"""Tests for Phase 2B — Conditional Exit Intelligence."""

from __future__ import annotations

import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from dod_bot_pkg.area_readiness import AreaReadinessManager
from dod_bot_pkg.command_gate import (
    CommandGate,
    FailedActionError,
    SpamLockoutError,
)
from dod_bot_pkg.db import (
    EXIT_FAILURE_CATEGORIES,
    BotDatabase,
    classify_exit_failure,
)
from dod_bot_pkg.equipment import EquipmentManager
from dod_bot_pkg.mapper import WorldMapper, find_shortest_path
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


class TestExitFailureClassification(unittest.TestCase):
    def test_all_seven_categories_classified_conservatively(self) -> None:
        self.assertEqual(len(EXIT_FAILURE_CATEGORIES), 7)

        cases = [
            (["Alas, you cannot go that way."], "permanent_blocked", True),
            (["There is no exit in that direction."], "permanent_blocked", True),
            (["The heavy oak door is closed."], "closed_door", False),
            (["The iron gate is locked."], "locked_door", False),
            (["You lack the silver key to open the locked door."], "locked_door", False),
            (["You need a boat to go there."], "missing_key_or_item", False),
            (["You lack the obsidian pass to enter."], "missing_key_or_item", False),
            (["You must be at least level 25 to enter."], "conditional_restriction", False),
            (["You must complete the Keepers quest before entering."], "conditional_restriction", False),
            (["Your alignment is too evil to enter the shrine."], "conditional_restriction", False),
            (["Only members of the Order are allowed inside."], "conditional_restriction", False),
            (["You must be flying to cross the chasm."], "conditional_restriction", False),
            (["You cannot swim across the rapids."], "conditional_restriction", False),
            (["You are too exhausted."], "temporary_failure", False),
            (["You must be standing."], "temporary_failure", False),
            (["No way! You are fighting for your life!"], "temporary_failure", False),
            (["A shimmering mist turns you back."], "unknown_failure", False),
            (["You can't."], "unknown_failure", False),
            (["Nothing happens."], "unknown_failure", False),
            (["refused_move"], "unknown_failure", False),
        ]
        for lines, exp_cat, exp_perm in cases:
            res = classify_exit_failure(lines)
            self.assertEqual(res["category"], exp_cat, f"lines={lines} -> {res}")
            self.assertEqual(res["is_permanent"], exp_perm, f"lines={lines} -> {res}")

        # Verify structured condition hints extracted cleanly
        lvl_res = classify_exit_failure(["You must be at least level 25 to enter."])
        self.assertEqual(lvl_res["required_condition"]["kind"], "level")
        self.assertEqual(lvl_res["required_condition"]["min_level"], 25)

        boat_res = classify_exit_failure(["You need a boat to cross the river."])
        self.assertEqual(boat_res["required_condition"]["kind"], "item")
        self.assertEqual(boat_res["required_condition"]["item_hint"], "boat")
        self.assertIn("boat", boat_res["required_condition"]["tokens"])

        key_lock = classify_exit_failure(["The gate is locked. You lack the brass key."])
        self.assertEqual(key_lock["category"], "locked_door")
        self.assertEqual(key_lock["required_condition"].get("item_hint"), "brass key")


class TestPhase2BConditionalExitIntelligence(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "phase2b.db"
        self.mono = FakeClock(500.0)
        self.utc = FakeUtcClock(1_760_000_000.0)
        self.db = BotDatabase(self.db_path, wall_clock=self.utc)

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def _init_basic_char(self, rk: str, vnum: int = 100) -> None:
        self.db.update_character_vitals(
            char_name="Alden",
            class_name="Warrior",
            race="Human",
            level=10,
            hp_cur=200,
            hp_max=200,
            mv_cur=100,
            mv_max=100,
            resource_type="mana",
            resource_cur=100,
            resource_max=100,
            alignment=0,
            position="standing",
            room_vnum=vnum,
            room_key=rk,
            room_title="Crossroads",
            room_area="Riverlands",
        )

    async def test_unknown_and_ambiguous_failures_never_become_permanent_and_survive_look(self) -> None:
        rk = self.db.upsert_room(100, "Crossroads", "Riverlands", visited=True)
        self.db.upsert_room_exit(rk, "north", verified=False)
        self._init_basic_char(rk, 100)

        sent: list[str] = []
        fail_next = True

        async def transport(cmd: str) -> list[str]:
            sent.append(cmd)
            if cmd == "look":
                return ["Crossroads", "A quiet crossroads.", "[Exits: north]"]
            if cmd == "north" and fail_next:
                return ["A shimmering mist turns you back."]
            return ["Northern Clearing", "Sunbeams pierce the mist.", "[Exits: south]"]

        gate = CommandGate(self.db, transport, clock=self.mono, wall_clock=self.utc)
        mapper = WorldMapper(self.db, gate, mirror_to_mudlet=False, clock=self.mono, wall_clock=self.utc)
        mapper.current_room_key = rk

        ok1, _ = await mapper.step_move("north")
        self.assertFalse(ok1)
        ex = self.db.get_room_exit(rk, "north")
        assert ex is not None
        self.assertEqual(ex["failure_category"], "unknown_failure")
        self.assertEqual(ex["is_permanent"], 0)
        self.assertIsNotNone(ex["failure_ts_utc"])
        self.assertGreater(float(ex["failure_ts_utc"]), 1_000_000_000.0)

        # Routine look must NOT wipe out stored failure state or overwrite blocked metadata
        await mapper.sync_current_room("Riverlands")
        ex_after_look = self.db.get_room_exit(rk, "north")
        assert ex_after_look is not None
        self.assertEqual(ex_after_look["failure_category"], "unknown_failure")
        self.assertEqual(ex_after_look["is_permanent"], 0)

        # Unchanged state within cooldown does NOT probe transport again
        self.utc.advance(60.0)
        self.mono.advance(60.0)
        ok2, _ = await mapper.step_move("north")
        self.assertFalse(ok2)
        self.assertEqual(sent.count("north"), 1)

        # After cooldown expires (>300s), it DOES reconsider and succeeds when cleared
        self.utc.advance(250.0)
        self.mono.advance(250.0)
        fail_next = False
        self.db.update_character_vitals(room_vnum=101)
        ok3, rk_new = await mapper.step_move("north")
        self.assertTrue(ok3)
        self.assertEqual(sent.count("north"), 2)
        self.assertNotEqual(rk_new, rk)
        ex_cleared = self.db.get_room_exit(rk, "north")
        assert ex_cleared is not None
        self.assertEqual(ex_cleared["verified"], 1)
        self.assertIsNone(ex_cleared["failure_category"])
        self.assertIsNone(ex_cleared["blocked_reason"])

    async def test_persistence_across_restart_and_legacy_db_migration(self) -> None:
        # 1. Verify legacy DB without Phase 2B columns migrates safely
        legacy_path = Path(self.tmp.name) / "legacy.db"
        conn = sqlite3.connect(str(legacy_path))
        conn.executescript(
            """
            CREATE TABLE rooms (
                room_key TEXT PRIMARY KEY,
                vnum INTEGER NOT NULL,
                title TEXT NOT NULL,
                area TEXT NOT NULL,
                description TEXT,
                exits_raw TEXT,
                sector TEXT,
                items_seen_json TEXT NOT NULL DEFAULT '[]',
                mobs_seen_json TEXT NOT NULL DEFAULT '[]',
                raw_ansi_look TEXT,
                flags TEXT,
                dangerous INTEGER NOT NULL DEFAULT 0,
                danger_reason TEXT,
                aggro_on_entry INTEGER NOT NULL DEFAULT 0,
                aggro_mob_name TEXT,
                aggro_mob_level INTEGER,
                is_quest_hub INTEGER NOT NULL DEFAULT 0,
                is_synthetic_vnum INTEGER NOT NULL DEFAULT 0,
                visited INTEGER NOT NULL DEFAULT 0,
                first_seen TEXT NOT NULL,
                last_seen TEXT NOT NULL
            );
            CREATE TABLE room_exits (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                from_room_key TEXT NOT NULL,
                direction TEXT NOT NULL,
                to_room_key TEXT,
                to_vnum INTEGER,
                door_name TEXT,
                is_closed INTEGER NOT NULL DEFAULT 0,
                is_locked INTEGER NOT NULL DEFAULT 0,
                key_used TEXT,
                is_secret INTEGER NOT NULL DEFAULT 0,
                discover_command TEXT,
                verified INTEGER NOT NULL DEFAULT 0,
                blocked_reason TEXT,
                UNIQUE(from_room_key, direction)
            );
            INSERT INTO rooms (room_key, vnum, title, area, visited, first_seen, last_seen)
            VALUES ('10::Gate::Old', 10, 'Gate', 'Old', 1, '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z');
            INSERT INTO room_exits (from_room_key, direction, blocked_reason)
            VALUES ('10::Gate::Old', 'north', 'cannot_go_that_way');
            INSERT INTO room_exits (from_room_key, direction, blocked_reason)
            VALUES ('10::Gate::Old', 'south', 'refused_move');
            INSERT INTO room_exits (from_room_key, direction, is_closed, is_locked, blocked_reason)
            VALUES ('10::Gate::Old', 'east', 1, 1, 'locked_no_key');
            """
        )
        conn.commit()
        conn.close()

        migrated = BotDatabase(legacy_path, wall_clock=self.utc)
        ex_n = migrated.get_room_exit("10::Gate::Old", "north")
        ex_s = migrated.get_room_exit("10::Gate::Old", "south")
        ex_e = migrated.get_room_exit("10::Gate::Old", "east")
        assert ex_n and ex_s and ex_e
        self.assertEqual(ex_n["failure_category"], "permanent_blocked")
        self.assertEqual(ex_n["is_permanent"], 1)
        self.assertEqual(ex_s["failure_category"], "unknown_failure")
        self.assertEqual(ex_s["is_permanent"], 0)
        self.assertEqual(ex_e["failure_category"], "locked_door")
        self.assertEqual(ex_e["is_permanent"], 0)
        migrated.close()

        # 2. Persist Phase 2B exit condition + inventory snapshot across close/reopen restart
        rk = self.db.upsert_room(200, "Dock", "Harbor", visited=True)
        self.db.upsert_room_exit(rk, "east", verified=False)
        self._init_basic_char(rk, 200)

        sent: list[str] = []

        async def tx(cmd: str) -> list[str]:
            sent.append(cmd)
            return ["You need a boat to cross the river."]

        gate = CommandGate(self.db, tx, clock=self.mono, wall_clock=self.utc)
        res = await gate.send("east")
        self.assertEqual(res.outcome, "refused_move")
        self.db.close()

        # Reopen fresh DB + EquipmentManager + CommandGate
        db2 = BotDatabase(self.db_path, wall_clock=self.utc)
        self.db = db2  # for tearDown cleanup
        ex_persisted = db2.get_room_exit(rk, "east")
        assert ex_persisted is not None
        self.assertEqual(ex_persisted["failure_category"], "missing_key_or_item")
        self.assertEqual(ex_persisted["is_permanent"], 0)
        self.assertAlmostEqual(float(ex_persisted["failure_ts_utc"]), self.utc(), places=2)

        # Still blocked after restart without a boat -> never hits transport
        async def tx2(cmd: str) -> list[str]:
            sent.append(cmd)
            return ["Far Shore", "Peat moss.", "[Exits: west]"]

        gate2 = CommandGate(db2, tx2, clock=self.mono, wall_clock=self.utc)
        with self.assertRaises(FailedActionError):
            await gate2.send("east")
        self.assertEqual(len(sent), 1)

        # Acquiring unrelated item ("a loaf of bread") via EquipmentManager must NOT reprobe!
        surv2 = SurvivalPlanner(db2, gate2, clock=self.mono, wall_clock=self.utc)
        eq2 = EquipmentManager(db2, gate2, surv2)
        eq2.parse_inventory_output(["You are carrying:", "  a loaf of bread"])
        with self.assertRaises(FailedActionError):
            await gate2.send("east")
        self.assertEqual(len(sent), 1)

        # Acquiring "a wooden boat" triggers immediate re-evaluation and clears failure!
        eq2.parse_inventory_output(["You are carrying:", "  a loaf of bread", "  a wooden boat"])
        db2.update_character_vitals(room_vnum=201)
        res_ok = await gate2.send("east")
        self.assertEqual(res_ok.outcome, "ok")
        self.assertEqual(len(sent), 2)
        ex_done = db2.get_room_exit(rk, "east")
        assert ex_done is not None
        self.assertIsNone(ex_done["failure_category"])
        self.assertIsNone(ex_done["blocked_reason"])

    async def test_level_quest_alignment_class_ability_and_anti_repeat_reprobe(self) -> None:
        rk = self.db.upsert_room(300, "Sanctum Gate", "Citadel", visited=True)
        for d in ("north", "east", "south", "west", "up"):
            self.db.upsert_room_exit(rk, d, verified=False)
        self._init_basic_char(rk, 300)

        sent: list[str] = []
        should_pass: set[str] = set()

        async def tx(cmd: str) -> list[str]:
            sent.append(cmd)
            if cmd in should_pass:
                return ["Inner Chamber", "Success.", "[Exits: south]"]
            if cmd == "north":
                return ["You must be at least level 20 to enter."]
            if cmd == "east":
                return ["You must complete the Citadel quest before entering."]
            if cmd == "south":
                return ["Your alignment must be good to pass."]
            if cmd == "west":
                return ["Only members of the Order are allowed."]
            if cmd == "up":
                return ["You must be flying to reach the ledge."]
            return ["Ok."]

        gate = CommandGate(self.db, tx, clock=self.mono, wall_clock=self.utc)
        for d in ("north", "east", "south", "west", "up"):
            res = await gate.send(d)
            self.assertEqual(res.outcome, "refused_move")

        # Repeated tries with unchanged state NEVER probe transport again
        for d in ("north", "east", "south", "west", "up"):
            with self.assertRaises(FailedActionError):
                await gate.send(d)
        self.assertEqual(len(sent), 5)

        # Level 15 is still below 20 -> north stays blocked; level 20 unlocks north!
        self.db.update_character_vitals(level=15)
        with self.assertRaises(FailedActionError):
            await gate.send("north")
        self.assertEqual(len(sent), 5)

        self.db.update_character_vitals(level=20)
        # Reprobe EVEN IF north STILL fails (e.g., another guard reason) updates failure_context_json -> no infinite retry!
        res_lvl_fail_again = await gate.send("north")
        self.assertEqual(res_lvl_fail_again.outcome, "refused_move")
        self.assertEqual(len(sent), 6)
        with self.assertRaises(FailedActionError):
            await gate.send("north")
        self.assertEqual(len(sent), 6)

        # Quest progression unlocks east
        self.db.upsert_quest_record("Citadel Trial", "Complete trial", status="completed")
        should_pass.add("east")
        self.assertEqual((await gate.send("east")).outcome, "ok")

        # Alignment change to good (>=350) unlocks south
        self.db.update_character_vitals(alignment=450)
        should_pass.add("south")
        self.assertEqual((await gate.send("south")).outcome, "ok")

        # Joining Order unlocks west
        self.db.update_character_vitals(order_member=1, order_name="Order")
        should_pass.add("west")
        self.assertEqual((await gate.send("west")).outcome, "ok")

        # Casting fly buff unlocks up
        self.db.set_kv("active_buffs", ["fly"])
        should_pass.add("up")
        self.assertEqual((await gate.send("up")).outcome, "ok")

    async def test_permanent_obstructions_never_reconsidered_after_state_changes(self) -> None:
        rk = self.db.upsert_room(400, "Dead End", "Caves", visited=True)
        self.db.upsert_room_exit(rk, "north", verified=False)
        self._init_basic_char(rk, 400)

        sent: list[str] = []

        async def tx(cmd: str) -> list[str]:
            sent.append(cmd)
            return ["Alas, you cannot go that way."]

        gate = CommandGate(self.db, tx, clock=self.mono, wall_clock=self.utc)
        res = await gate.send("north")
        self.assertEqual(res.outcome, "refused_move")
        ex = self.db.get_room_exit(rk, "north")
        assert ex is not None
        self.assertEqual(ex["failure_category"], "permanent_blocked")
        self.assertEqual(ex["is_permanent"], 1)

        # Advance time, level up, add keys, complete quests, gain fly -> STILL excluded forever
        self.utc.advance(10_000.0)
        self.mono.advance(10_000.0)
        self.db.update_character_vitals(level=50, alignment=900, order_member=1)
        self.db.add_keep_item("a skeleton key", reason="key", keyword="key")
        self.db.set_kv("active_buffs", ["fly", "pass door"])
        self.db.upsert_quest_record("All Quests", "Done", status="completed")

        with self.assertRaises(FailedActionError):
            await gate.send("north")
        self.assertEqual(len(sent), 1)
        self.assertEqual(self.db.get_unexplored_exits_from(rk, now_utc=self.utc(), include_reprobable=True), [])

    async def test_pathfinding_prefers_open_route_and_preserves_one_way_edges(self) -> None:
        r_a = self.db.upsert_room(500, "Plaza", "Town", visited=True)
        r_b = self.db.upsert_room(501, "Gatehouse", "Town", visited=True)
        r_c = self.db.upsert_room(502, "Vault", "Town", visited=True)
        r_d = self.db.upsert_room(503, "Alley 1", "Town", visited=True)
        r_e = self.db.upsert_room(504, "Alley 2", "Town", visited=True)
        r_f = self.db.upsert_room(505, "Alley 3", "Town", visited=True)
        self._init_basic_char(r_a, 500)

        # Direct shortcut: A --north--> B --north--> C (A->B has a locked door; B->C is open)
        self.db.upsert_room_exit(r_a, "north", to_room_key=r_b, to_vnum=501, verified=True)
        self.db.upsert_room_exit(r_b, "north", to_room_key=r_c, to_vnum=502, verified=True)
        self.db.record_exit_failure(r_a, "north", ["The gate is locked. You lack the silver key."], now_utc=self.utc())

        # Longer verified open 4-hop detour: A --east--> D --east--> E --east--> F --east--> C
        # Also verify directed one-way edge: no reverse edges are inserted!
        self.db.upsert_room_exit(r_a, "east", to_room_key=r_d, to_vnum=503, verified=True)
        self.db.upsert_room_exit(r_d, "east", to_room_key=r_e, to_vnum=504, verified=True)
        self.db.upsert_room_exit(r_e, "east", to_room_key=r_f, to_vnum=505, verified=True)
        self.db.upsert_room_exit(r_f, "east", to_room_key=r_c, to_vnum=502, verified=True)

        # 1. Without key & with open detour: chooses 4-hop open detour
        p1 = find_shortest_path(self.db, r_a, r_c, now_utc=self.utc())
        self.assertEqual([d for d, _ in p1 or []], ["east", "east", "east", "east"])

        # 2. Even AFTER gaining silver key, verified open route STILL beats unverified conditional reprobe shortcut
        self.db.set_inventory_snapshot([{"name": "a silver key", "keyword": "key"}])
        p2 = find_shortest_path(self.db, r_a, r_c, now_utc=self.utc())
        self.assertEqual([d for d, _ in p2 or []], ["east", "east", "east", "east"])

        # 3. One-way edges: reverse path from C to A is NOT synthesized
        self.assertIsNone(find_shortest_path(self.db, r_c, r_a, now_utc=self.utc()))

        # 4. When open detour is blocked/removed, A->C blocked without key, then unlocked with key!
        self.db.record_exit_failure(r_e, "east", ["Alas, you cannot go that way."], now_utc=self.utc())
        self.db.set_inventory_snapshot([])
        self.assertIsNone(find_shortest_path(self.db, r_a, r_c, now_utc=self.utc()))

        self.db.set_inventory_snapshot([{"name": "a silver key", "keyword": "key"}])
        p3 = find_shortest_path(self.db, r_a, r_c, now_utc=self.utc())
        self.assertEqual(p3, [("north", r_b), ("north", r_c)])

        # Closed unlocked door is passable directly in pathfinding (cost 2)
        self.db.upsert_room_exit(r_d, "north", to_room_key=r_b, to_vnum=501, is_closed=True, verified=True)
        self.db.record_exit_failure(r_d, "north", ["The door is closed."], now_utc=self.utc())
        p_closed = find_shortest_path(self.db, r_d, r_b, now_utc=self.utc())
        self.assertEqual(p_closed, [("north", r_b)])

    async def test_world_mapper_and_area_readiness_reconsider_locked_frontier_with_key(self) -> None:
        self.db.upsert_area("Green Valley", "Green Valley 5-10", rec_min_level=5, rec_max_level=10, avg_mob_level=6)
        r_start = self.db.upsert_room(600, "Valley Entrance", "Green Valley", visited=True)
        r_door = self.db.upsert_room(601, "Locked Tower Base", "Green Valley", visited=True)
        self.db.upsert_room_exit(r_start, "east", to_room_key=r_door, to_vnum=601, verified=True)
        self.db.upsert_room_exit(r_door, "west", to_room_key=r_start, to_vnum=600, verified=True)
        self.db.upsert_room_exit(r_door, "north", is_closed=True, is_locked=True, verified=False)
        self.db.record_exit_failure(r_door, "north", ["The iron door is locked. You lack the brass key."], now_utc=self.utc())

        self.db.update_character_vitals(
            char_name="Vera",
            class_name="Cleric",
            race="Human",
            level=10,
            hp_cur=180,
            hp_max=180,
            mv_cur=120,
            mv_max=120,
            resource_type="mana",
            resource_cur=150,
            resource_max=150,
            room_vnum=600,
            room_key=r_start,
            room_area="Green Valley",
        )
        self.db.upsert_skill("Cleric", "Spell", 5, "cure serious", 85)
        self.db.upsert_skill("Cleric", "Spell", 8, "word of recall", 85)
        self.db.upsert_character_skill(
            char_name="Vera", class_name="Cleric", skill_type="Spell",
            skill_name="cure serious", unlocked_level=5, current_pct=85, adept_pct=85, category="survival",
        )
        self.db.upsert_character_skill(
            char_name="Vera", class_name="Cleric", skill_type="Spell",
            skill_name="word of recall", unlocked_level=8, current_pct=85, adept_pct=85, category="survival",
        )
        for slot, name in (("wield", "a mace"), ("body", "chain mail"), ("head", "helm")):
            self.db.upsert_equipped_gear(slot=slot, item_key=None, item_name=name, keyword=name.split()[-1], score=10.0)

        readiness = AreaReadinessManager(self.db, wall_clock=self.utc)
        # Without brass key -> no eligible frontier
        self.assertIsNone(readiness.pick_next_area_frontier())

        # Gain brass key -> frontier surfaces!
        self.db.set_inventory_snapshot([{"name": "a brass key", "keyword": "key"}])
        fr = readiness.pick_next_area_frontier()
        self.assertIsNotNone(fr)
        assert fr is not None
        self.assertEqual(fr["room_key"], r_door)
        self.assertEqual(fr["direction"], "north")

        # Full WorldMapper.explore navigates there, unlocks + opens door, maps room 602, and clears failure
        sent: list[str] = []

        async def tx(cmd: str) -> list[str]:
            sent.append(cmd)
            if cmd == "east":
                self.db.update_character_vitals(room_vnum=601)
                return ["Locked Tower Base", "Stone foyer.", "[Exits: (north) west]"]
            if cmd == "open north":
                if "unlock north" in sent:
                    return ["You open the door."]
                return ["The iron door is locked."]
            if cmd == "unlock north":
                return ["*Click* You unlock the iron door with a brass key."]
            if cmd == "north":
                self.db.update_character_vitals(room_vnum=602)
                return ["Tower Study", "Dusty shelves.", "[Exits: south]"]
            return ["Ok."]

        gate = CommandGate(self.db, tx, clock=self.mono, wall_clock=self.utc)
        mapper = WorldMapper(
            self.db,
            gate,
            mirror_to_mudlet=False,
            clock=self.mono,
            wall_clock=self.utc,
            area_readiness=readiness,
        )
        mapper.current_room_key = r_start
        steps = await mapper.explore(max_steps=10)
        self.assertGreaterEqual(steps, 2)
        self.assertIn("unlock north", sent)
        ex_unlocked = self.db.get_room_exit(r_door, "north")
        assert ex_unlocked is not None
        self.assertEqual(ex_unlocked["verified"], 1)
        self.assertIsNone(ex_unlocked["failure_category"])
        self.assertIsNotNone(self.db.get_room("602::Tower Study::Green Valley"))

    async def test_command_gate_safety_protections_preserved(self) -> None:
        rk = self.db.upsert_room(700, "Square", "Midgaard", visited=True)
        self._init_basic_char(rk, 700)

        sent: list[str] = []

        async def tx(cmd: str) -> list[str]:
            sent.append(cmd)
            if len(sent) == 4:
                return ["You have entered the same command more than 20 consecutive times."]
            return ["Nothing happens."]

        gate = CommandGate(self.db, tx, clock=self.mono, wall_clock=self.utc)
        for _ in range(3):
            res = await gate.send("search", respect_cooldown=False)
            self.assertEqual(res.outcome, "failed")
        with self.assertRaises(FailedActionError):
            await gate.send("search", respect_cooldown=False)

        self.mono.advance(35.0)
        self.utc.advance(35.0)
        with self.assertRaises(SpamLockoutError):
            await gate.send("search", respect_cooldown=False)
        with self.assertRaises(SpamLockoutError):
            await gate.send("look")


if __name__ == "__main__":
    unittest.main()
