from __future__ import annotations

import asyncio
import dataclasses
import tempfile
import unittest
from pathlib import Path

from dod_bot_pkg.brain import BotBrain
from dod_bot_pkg.catalogue import CatalogueManager
from dod_bot_pkg.combat import CombatActionSpec, CombatEngine
from dod_bot_pkg.command_gate import CommandGate
from dod_bot_pkg.config import BotConfig
from dod_bot_pkg.db import BotDatabase
from dod_bot_pkg.equipment import EquipmentManager
from dod_bot_pkg.ladder import AreaLadderManager, KnatSurveyManager
from dod_bot_pkg.learning import LearningEngine
from dod_bot_pkg.mapper import WorldMapper
from dod_bot_pkg.orchestrator import BotOrchestrator
from dod_bot_pkg.parser import StreamParser
from dod_bot_pkg.planner import TaskPlanner
from dod_bot_pkg.skills import SkillsManager
from dod_bot_pkg.supplies import SuppliesManager
from dod_bot_pkg.survival import SurvivalPlanner


class FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.t = start

    def __call__(self) -> float:
        return self.t

    def advance(self, dt: float) -> float:
        self.t += dt
        return self.t


class TestAreaLadderAndKnatSurvey(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = str(Path(self._tmp.name) / "ladder_knat.db")
        self.report_path = Path(self._tmp.name) / "knat_report.txt"
        self.clock = FakeClock(1000.0)
        self.config = BotConfig(
            db_path=self.db_path,
            knat_report_path=str(self.report_path),
            knat_gold_floor=50,
            knat_min_heal_stock=5,
            knat_max_refused_attempts=3,
            leave_keep_level=12,
            allow_guard_hunting=False,
        )
        self.db = BotDatabase(self.db_path)

    def tearDown(self) -> None:
        self.db.close()
        self._tmp.cleanup()

    def _build_stack(self, transport):
        gate = CommandGate(self.db, transport, clock=self.clock)
        surv = SurvivalPlanner(self.db, gate, clock=self.clock)
        cat = CatalogueManager(self.db, gate, surv, clock=self.clock, config=self.config)
        eq = EquipmentManager(self.db, gate, surv, cat, clock=self.clock)
        sk = SkillsManager(self.db, gate, surv)
        learn = LearningEngine(self.db, equipment=eq, clock=self.clock)
        sup = SuppliesManager(self.db, gate, equipment=eq)
        ladder = AreaLadderManager(self.db, gate, config=self.config, clock=self.clock)
        knat = KnatSurveyManager(
            self.db,
            gate,
            catalogue=cat,
            equipment=eq,
            supplies=sup,
            survival=surv,
            ladder=ladder,
            config=self.config,
            clock=self.clock,
        )
        combat = CombatEngine(
            self.db,
            gate,
            surv,
            cat,
            ladder=ladder,
            knat_survey=knat,
            config=self.config,
            clock=self.clock,
        )
        mapper = WorldMapper(self.db, gate, clock=self.clock, catalogue=cat)
        planner = TaskPlanner(
            self.db,
            surv,
            combat,
            sk,
            eq,
            learning=learn,
            mapper=mapper,
            supplies=sup,
            catalogue=cat,
            ladder=ladder,
            knat_survey=knat,
        )
        return {
            "gate": gate,
            "surv": surv,
            "cat": cat,
            "eq": eq,
            "sk": sk,
            "learn": learn,
            "sup": sup,
            "ladder": ladder,
            "knat": knat,
            "combat": combat,
            "mapper": mapper,
            "planner": planner,
        }

    # ------------------------------------------------------------------
    # PART 1: Area Ladder & Route Hints & Level/XP Progression
    # ------------------------------------------------------------------
    def test_area_ladder_seeded_and_route_hint_verified_by_room_text(self) -> None:
        rooms = {
            1: {"title": "Recall Shrine", "area": "Knat", "desc": "Recall point 1.", "exits": {"northeast": 2}},
            2: {"title": "Forest Gate", "area": "Knat", "desc": "A trail climbs up.", "exits": {"up": 3}},
            3: {
                "title": "Lush Canopy",
                "area": "Tropical Forest",
                "desc": "Lush green canopy of the Tropical Forest surrounds you.",
                "exits": {"down": 2},
            },
        }
        cur_vnum = 1
        for vnum, info in rooms.items():
            rk = self.db.upsert_room(vnum, info["title"], info["area"], description=info["desc"], visited=(vnum == 1))
            for d, dest in info["exits"].items():
                dest_info = rooms[dest]
                dest_key = f"{dest}::{dest_info['title']}::{dest_info['area']}"
                self.db.upsert_room_exit(rk, d, to_room_key=dest_key, to_vnum=dest, verified=True)

        self.db.update_character_vitals(
            room_vnum=1,
            room_title="Recall Shrine",
            room_area="Knat",
            room_key="1::Recall Shrine::Knat",
        )

        async def transport(cmd: str) -> list[str]:
            nonlocal cur_vnum
            dirs = {"ne": "northeast", "northeast": "northeast", "u": "up", "up": "up"}
            if cmd in dirs and dirs[cmd] in rooms[cur_vnum]["exits"]:
                cur_vnum = rooms[cur_vnum]["exits"][dirs[cmd]]
                r = rooms[cur_vnum]
                rk = f"{cur_vnum}::{r['title']}::{r['area']}"
                self.db.update_character_vitals(
                    room_vnum=cur_vnum, room_title=r["title"], room_area=r["area"], room_key=rk
                )
                return [
                    r["title"],
                    r["desc"],
                    f"Exits: {' '.join(r['exits'].keys())}",
                    f"[120/120hp 100/100mana 110/110mv Room: <#{cur_vnum}> ] >",
                ]
            return ["Alas, you cannot go that way."]

        stack = self._build_stack(transport)
        ladder_rows = {r["area"]: r for r in self.db.get_area_ladder()}
        self.assertIn("Hobgoblin Keep", ladder_rows)
        self.assertIn("Knat", ladder_rows)
        self.assertIn("Tropical Forest", ladder_rows)
        self.assertIn("Towers Pendant", ladder_rows)
        self.assertEqual(int(ladder_rows["Tropical Forest"]["verified"]), 0)
        self.assertIsNotNone(self.db.match_roaming_aggro("a hoard of lemmings"))

        # Wrong / missing exit in hint refuses without guessing
        bad = asyncio.run(
            stack["ladder"].follow_route_hint(
                "Tropical Forest",
                mapper=stack["mapper"],
                route_hint="west",
            )
        )
        self.assertFalse(bad["arrived"])
        self.assertFalse(bad["verified"])
        self.assertIn("unverified_exit", bad["reason"])

        # Valid step-by-step hint confirms by room text and marks verified=True
        ok = asyncio.run(
            stack["ladder"].follow_route_hint(
                "Tropical Forest",
                mapper=stack["mapper"],
                route_hint="ne, u",
                confirm_markers=("tropical forest", "lush green canopy"),
            )
        )
        self.assertTrue(ok["arrived"])
        self.assertTrue(ok["verified"])
        tf_after = self.db.get_area_ladder("Tropical Forest")[0]
        self.assertEqual(int(tf_after["verified"]), 1)

    def test_planner_leaves_keep_when_xp_drops_or_level_exceeds_leave_keep_level(self) -> None:
        r_keep = self.db.upsert_room(1607, "Courtyard", "Hobgoblin Keep", visited=True)
        self.db.upsert_area("Hobgoblin Keep", level_range="1-12", raw_line="Hobgoblin Keep 1-12", rec_min_level=1, rec_max_level=12)
        self.db.upsert_area("Tropical Forest", level_range="8-16", raw_line="Tropical Forest 8-16", rec_min_level=8, rec_max_level=16)
        self.db.update_character_vitals(
            char_name="Kaelen",
            class_name="Warrior",
            level=10,
            hp_cur=200,
            hp_max=200,
            resource_type="mana",
            resource_cur=150,
            resource_max=150,
            mv_cur=150,
            mv_max=150,
            room_vnum=1607,
            room_title="Courtyard",
            room_area="Hobgoblin Keep",
            room_key=r_keep,
        )
        self.db.set_kv("active_hunt_target", "orc")

        stack = self._build_stack(lambda _c: asyncio.sleep(0, result=[]))

        # Log 15 identical kills in Keep with diminishing XP so repeat-kill penalty drops XP/hr below Tropical Forest (2400)
        for idx in range(15):
            xp = 60 if idx < 5 else 2
            self.db.record_kill(
                mob_name="orc guard",
                room_key=r_keep,
                room_vnum=1607,
                area="Hobgoblin Keep",
                xp_gained=xp,
                damage_taken=2,
                time_to_kill_sec=60.0,
            )

        plan_xp = stack["planner"].plan_next_task(self.db.get_character_state())
        self.assertEqual(plan_xp.task_type, "travel")
        self.assertEqual(plan_xp.target, "Tropical Forest")
        self.assertEqual(plan_xp.metadata.get("action"), "relocate_zone")

        # Reset kill_history, test configurable leave_keep_level=10 at Lv 11 -> Tropical Forest, and Lv 13 (>12)
        self.db.conn.execute("DELETE FROM kill_history")
        self.db.conn.commit()
        stack["ladder"].set_leave_keep_level(10)
        self.db.update_character_vitals(level=11)
        plan_lvl11 = stack["planner"].plan_next_task(self.db.get_character_state())
        self.assertEqual(plan_lvl11.task_type, "travel")
        self.assertEqual(plan_lvl11.target, "Tropical Forest")

        stack["ladder"].set_leave_keep_level(12)
        self.db.update_character_vitals(level=13)
        plan_lvl = stack["planner"].plan_next_task(self.db.get_character_state())
        self.assertEqual(plan_lvl.task_type, "travel")
        self.assertIn(plan_lvl.target, ("Tropical Forest", "Towers Pendant"))

        # Level 20 character graduated Keep long ago -> recommends Towers Pendant (12-22)
        self.db.update_character_vitals(level=20)
        plan_20 = stack["planner"].plan_next_task(self.db.get_character_state())
        self.assertEqual(plan_20.task_type, "travel")
        self.assertEqual(plan_20.target, "Towers Pendant")

    # ------------------------------------------------------------------
    # PART 1: Roaming Aggro (Lemmings + 1-Round Attack Learning + No Random Flee)
    # ------------------------------------------------------------------
    def test_roaming_aggro_lemmings_retreat_never_flee_and_auto_learn_fast_aggro(self) -> None:
        r_trail = self.db.upsert_room(500, "Dusty Trail", "Tropical Forest", visited=True)
        r_west = self.db.upsert_room(501, "Shaded Grove", "Tropical Forest", visited=True)
        r_recall = self.db.upsert_room(1, "Knat Square", "Knat", visited=True)
        self.db.upsert_room_exit(r_trail, "west", to_room_key=r_west, to_vnum=501, verified=True)
        self.db.upsert_room_exit(r_trail, "east", to_room_key="502::Deep Trail::Tropical Forest", to_vnum=502, verified=True)
        self.db.set_kv("recall_room_key", r_recall)

        # Seed `help flee` indicating flee direction is random
        self.db.upsert_help_topic(
            primary_keyword="FLEE",
            min_level=0,
            aliases=["FLEE"],
            keywords_raw="FLEE",
            body_raw_ansi="Flee moves you in a random direction out of combat.",
            body_plain="Flee moves you in a random direction out of combat.",
        )

        self.db.update_character_vitals(
            char_name="Kaelen",
            class_name="Warrior",
            level=10,
            hp_cur=180,
            hp_max=180,
            resource_type="mana",
            resource_cur=100,
            resource_max=100,
            mv_cur=100,
            mv_max=100,
            room_vnum=500,
            room_title="Dusty Trail",
            room_area="Tropical Forest",
            room_key=r_trail,
            in_combat=0,
        )

        sent: list[str] = []

        async def transport(cmd: str) -> list[str]:
            sent.append(cmd)
            if cmd == "west":
                self.db.update_character_vitals(room_vnum=501, room_title="Shaded Grove", room_key=r_west)
                return ["Shaded Grove", "Exits: east", "[180/180hp 100/100mana 99/100mv Room: <#501> ] >"]
            if cmd == "recall":
                self.db.update_character_vitals(room_vnum=1, room_title="Knat Square", room_area="Knat", room_key=r_recall, in_combat=0)
                return ["Knat Square", "[180/180hp 100/100mana 99/100mv Room: <#1> ] >"]
            return ["Ok."]

        stack = self._build_stack(transport)

        # Bare arrival line ("a hoard of lemmings arrives.") is recognised
        parser = StreamParser()
        evts = parser.feed_line("a hoard of lemmings arrives.")
        self.assertEqual(evts[0].kind, "combat_arrival")
        self.assertIn("lemmings", evts[0].data["mob"].lower())

        # Feeding arrival line triggers roaming threat alert, never adds to active combat
        stack["combat"].feed_line("a hoard of lemmings arrives from the east.")
        self.assertIsNone(stack["combat"].active_fight)
        plan = stack["planner"].plan_next_task(self.db.get_character_state())
        self.assertEqual(plan.task_type, "roaming_retreat")

        # Retreats away from east (goes west) and NEVER uses `flee`
        ret1 = asyncio.run(
            stack["ladder"].retreat_from_roaming_aggro(mapper=stack["mapper"], combat=stack["combat"])
        )
        self.assertTrue(ret1["retreated"])
        self.assertEqual(ret1["method"], "move_away")
        self.assertEqual(ret1["direction"], "west")
        self.assertFalse(ret1["used_flee"])
        self.assertNotIn("flee", sent)

        # Never engage lemmings directly
        blk = asyncio.run(
            stack["combat"].run_combat_step("lemmings", [CombatActionSpec("kill", "basic")])
        )
        self.assertEqual(blk["outcome"], "roaming_aggro_avoided")

        # When already in combat and flee is random -> uses `recall`, NEVER `flee`
        self.db.update_character_vitals(room_vnum=500, room_key=r_trail, in_combat=1)
        stack["ladder"].flag_roaming_threat("a hoard of lemmings", direction_from="east", room_key=r_trail)
        sent.clear()
        ret2 = asyncio.run(
            stack["ladder"].retreat_from_roaming_aggro(mapper=stack["mapper"], combat=stack["combat"])
        )
        self.assertTrue(ret2["retreated"])
        self.assertEqual(ret2["method"], "recall")
        self.assertIn("recall", sent)
        self.assertNotIn("flee", sent)

        # Any mob attacking within 1 round of appearing is learned into `roaming_aggro`
        self.db.update_character_vitals(room_vnum=500, room_key=r_trail, in_combat=0)
        stack["combat"].feed_line("A rabid badger arrives.")
        stack["combat"].feed_line("A rabid badger mauls you for 18 damage!")
        self.assertTrue(stack["ladder"].is_roaming_aggro_mob("a rabid badger"))
        learned_rows = {r["mob_pattern"]: r for r in self.db.get_roaming_aggro()}
        self.assertIn("rabid badger", learned_rows)
        self.assertEqual(learned_rows["rabid badger"]["source"], "observed_fast_aggro")

    # ------------------------------------------------------------------
    # PART 2: Knat Street Survey, Guard Laws, Gold-Floored Shopping, Report
    # ------------------------------------------------------------------
    def test_knat_street_survey_records_all_entities_guard_gear_and_stops_on_hostile(self) -> None:
        knat_map = {
            10: {
                "title": "Knat Market Square",
                "desc": "Guards patrol near a quest clerk booth and guild trainer.",
                "mobs": [
                    "A Knat guard is standing here.",
                    "Theodore Dobbins strolls past.",
                    "The quest clerk stands behind a desk. Type quest to begin or say 'quest'.",
                    "Master Eldrin the Trainer stands here.",
                ],
                "exits": {"north": 11, "east": 12, "south": 13},
            },
            11: {
                "title": "Nestor's Apothecary",
                "desc": "Shelves of healing scrolls and maps line Nestor's shop.",
                "mobs": ["Nestor smiles warmly."],
                "exits": {"south": 10},
                "list": [
                    "[Lv Price] Item",
                    "[ 1 15 gold] (unlimited) a scroll of wehesl",
                    "[ 1 40 gold] (unlimited) the Book of the lands",
                    "[ 1 5 gold] (unlimited) a loaf of bread",
                    "[ 1 6 gold] (unlimited) a waterskin",
                    "[ 5 90 gold] (unlimited) a cursed trinket",
                ],
            },
            12: {
                "title": "Knat Blacksmith & Armory",
                "desc": "The blacksmith hammers at a hot forge.",
                "mobs": ["Borin the Blacksmith stands here."],
                "exits": {"west": 10},
                "list": [
                    "[Lv Price] Item",
                    "[ 5 120 gold] (unlimited) a chain mail shirt",
                ],
            },
            13: {
                "title": "Bank of Knat",
                "desc": "Heavy iron vaults line the Bank of Knat.",
                "mobs": ["The town banker waits behind the counter."],
                "exits": {"north": 10},
            },
        }
        cur_vnum = 10
        for vnum, info in knat_map.items():
            rk = self.db.upsert_room(
                vnum, info["title"], "Knat", description=info["desc"], mobs_seen=info["mobs"], visited=(vnum == 10)
            )
            for d, dst in info["exits"].items():
                d_key = f"{dst}::{knat_map[dst]['title']}::Knat"
                self.db.upsert_room_exit(rk, d, to_room_key=d_key, to_vnum=dst, verified=True)

        self.db.update_character_vitals(
            char_name="Kaelen",
            class_name="Warrior",
            level=10,
            hp_cur=200,
            hp_max=200,
            resource_type="mana",
            resource_cur=120,
            resource_max=120,
            mv_cur=150,
            mv_max=150,
            charisma=14,
            gold=300,
            room_vnum=10,
            room_title="Knat Market Square",
            room_area="Knat",
            room_key="10::Knat Market Square::Knat",
            practice_points=0,
        )
        self.db.upsert_skill("Warrior", "spell", 1, "identify", 85)

        async def transport(cmd: str) -> list[str]:
            nonlocal cur_vnum
            if cmd in knat_map[cur_vnum]["exits"]:
                cur_vnum = knat_map[cur_vnum]["exits"][cmd]
                r = knat_map[cur_vnum]
                rk = f"{cur_vnum}::{r['title']}::Knat"
                self.db.update_character_vitals(
                    room_vnum=cur_vnum, room_title=r["title"], room_area="Knat", room_key=rk
                )
                return [
                    r["title"],
                    r["desc"],
                    *r["mobs"],
                    f"Exits: {' '.join(r['exits'].keys())}",
                    f"[200/200hp 120/120mana 150/150mv Room: <#{cur_vnum}> ] >",
                ]
            if cmd == "look":
                r = knat_map[cur_vnum]
                return [r["title"], r["desc"], *r["mobs"]]
            if cmd == "look guard":
                return [
                    "A Knat guard is using:",
                    "<wielded>           (Magical) a steel halberd",
                    "<worn on body>      a guard breastplate",
                ]
            if cmd == "list":
                return knat_map[cur_vnum].get("list", ["There is nothing for sale here."])
            return ["Ok."]

        stack = self._build_stack(transport)

        # Planner picks first-arrival survey in Knat
        plan = stack["planner"].plan_next_task(self.db.get_character_state())
        self.assertEqual(plan.task_type, "survey")
        self.assertEqual(plan.metadata.get("action"), "knat_survey")

        res = asyncio.run(stack["knat"].run_street_survey(mapper=stack["mapper"]))
        self.assertTrue(res["completed"])
        self.assertEqual(res["rooms_surveyed"], 4)

        roles = {e["role"] for e in self.db.get_knat_entities()}
        for expected_role in ("guard", "theodore_dobbins", "quest_clerk", "trainer", "nestor", "shop", "blacksmith", "bank"):
            self.assertIn(expected_role, roles)

        # Guards equipment recorded with source='Knat guard'
        guard_gear = self.db.conn.execute(
            "SELECT * FROM items WHERE source = 'Knat guard'"
        ).fetchall()
        self.assertGreaterEqual(len(guard_gear), 2)

        # Shops recorded with Charisma=14
        shop_items = self.db.conn.execute("SELECT * FROM shop_items").fetchall()
        self.assertGreaterEqual(len(shop_items), 6)
        self.assertTrue(all(int(r["charisma_seen"]) == 14 for r in shop_items))

        # Stop checks: HP drop, hostile arrival, corpse timer
        self.db.set_kv("knat_survey_done", False)
        self.db.set_kv("knat_surveyed_rooms", [])
        self.db.update_character_vitals(hp_cur=150)
        stop_hp = stack["knat"]._check_survey_stop(start_hp=200)
        self.assertEqual(stop_hp, "hp_dropped")

        stop_hostile = stack["knat"]._check_survey_stop(start_hp=150, lines=["a hoard of lemmings arrives."])
        self.assertEqual(stop_hostile, "hostile_appeared")

        stack["surv"].start_corpse_timer(room_vnum=50, room_key="50::Cave::Forest")
        self.assertFalse(stack["knat"].needs_survey())
        stop_corpse = stack["knat"]._check_survey_stop(start_hp=150)
        self.assertEqual(stop_corpse, "corpse_timer_active")

    def test_guard_hunting_blocked_until_help_laws_read_and_enabled(self) -> None:
        r_sq = self.db.upsert_room(10, "Knat Square", "Knat", visited=True)
        self.db.update_character_vitals(level=15, room_vnum=10, room_area="Knat", room_key=r_sq)
        self.db.set_kv("active_hunt_target", "Knat guard")

        sent: list[str] = []

        async def transport(cmd: str) -> list[str]:
            sent.append(cmd)
            if cmd == "help laws":
                return [
                    "LAWS OF KNAT: Attacking a citizen or Knat guard marks you WANTED and KILLER.",
                    "Guards will attack on sight and throw criminals in jail with a heavy fine.",
                ]
            if cmd in ("help guard", "help guards"):
                return ["Guards enforce city laws and carry severe alignment and death penalties."]
            return ["Ok."]

        stack = self._build_stack(transport)

        # Default allow_guard_hunting=False blocks both planner & combat
        self.assertFalse(self.config.allow_guard_hunting)
        plan = stack["planner"].plan_next_task(self.db.get_character_state())
        self.assertNotEqual(plan.target, "Knat guard")

        res_block = asyncio.run(
            stack["combat"].run_combat_step("guard", [CombatActionSpec("kill", "basic")])
        )
        self.assertEqual(res_block["outcome"], "guard_hunting_disabled")
        self.assertNotIn("kill guard", sent)

        # Even if flipped True before reading help laws -> still blocked
        new_cfg = dataclasses.replace(self.config, allow_guard_hunting=True)
        stack["knat"].config = new_cfg
        ok_pre, why_pre = stack["knat"].can_attack_guard()
        self.assertFalse(ok_pre)
        self.assertIn("help_laws", why_pre)

        # Reading `help laws` + `help guard` learns consequences & reports to user
        rep = asyncio.run(stack["knat"].inspect_guard_laws_and_help())
        self.assertIn("laws", rep["topics_read"])
        self.assertIn("WANTED_FLAG_TRIGGERED", rep["consequences"])
        self.assertTrue(rep["reported_to_user"])
        ok_post, _ = stack["knat"].can_attack_guard()
        self.assertTrue(ok_post)

    def test_knat_shopping_priority_gold_floor_refusal_cap_and_report(self) -> None:
        r_nestor = self.db.upsert_room(11, "Nestor's Shop", "Knat", visited=True)
        r_smith = self.db.upsert_room(12, "Knat Armory", "Knat", visited=True)
        r_bank = self.db.upsert_room(13, "Bank of Knat", "Knat", visited=True)
        self.db.upsert_room_exit(r_nestor, "east", to_room_key=r_smith, to_vnum=12, verified=True)
        self.db.upsert_room_exit(r_smith, "west", to_room_key=r_nestor, to_vnum=11, verified=True)
        self.db.upsert_room_exit(r_nestor, "south", to_room_key=r_bank, to_vnum=13, verified=True)
        self.db.upsert_room_exit(r_bank, "north", to_room_key=r_nestor, to_vnum=11, verified=True)

        # Seed shops & items
        sk_n = self.db.upsert_shop("Nestor", r_nestor, 11, "Knat", "list")
        self.db.upsert_shop_item(sk_n, "a scroll of wehesl", 15, "gold", 1, "unlimited", "15g wehesl", charisma_seen=14)
        self.db.upsert_shop_item(sk_n, "the Book of the lands", 40, "gold", 1, "unlimited", "40g book", charisma_seen=14)
        self.db.upsert_shop_item(sk_n, "a loaf of bread", 5, "gold", 1, "unlimited", "5g bread", charisma_seen=14)
        self.db.upsert_shop_item(sk_n, "a waterskin", 6, "gold", 1, "unlimited", "6g water", charisma_seen=14)

        sk_s = self.db.upsert_shop("Borin", r_smith, 12, "Knat", "list")
        self.db.upsert_shop_item(sk_s, "a chain mail shirt", 120, "gold", 5, "unlimited", "120g shirt", charisma_seen=14)

        # Identify chain mail shirt & guard gear so `best_known_loadout` prefers it and report shows guard gear
        self.db.upsert_item(
            name="a chain mail shirt",
            keywords="shirt",
            item_type="armor",
            wear_location="body",
            level=5,
            value=120,
            stats=[("armor class", "-5"), ("hp", "+15")],
            source="shop:Borin",
        )
        self.db.upsert_item(
            name="a guard breastplate",
            keywords="breastplate",
            item_type="armor",
            wear_location="body",
            source="Knat guard",
            origin_mob="A Knat guard",
        )

        # Low heal stock (0 < 5) and 250 gold, floor = 50 -> buys 5x15=75g heals, then 40g book, then 5g bread, 6g water
        # Remaining gold = 250 - 75 - 40 - 5 - 6 = 124g -> shirt costs 120g -> 124-120=4 < floor 50 -> MUST NOT BUY shirt!
        self.db.update_character_vitals(
            char_name="Kaelen",
            class_name="Warrior",
            level=10,
            hp_cur=200,
            hp_max=200,
            gold=250,
            charisma=14,
            room_vnum=11,
            room_title="Nestor's Shop",
            room_area="Knat",
            room_key=r_nestor,
        )

        bought_cmds: list[str] = []

        async def transport(cmd: str) -> list[str]:
            bought_cmds.append(cmd)
            if cmd == "east":
                self.db.update_character_vitals(room_vnum=12, room_key=r_smith)
                return ["Knat Armory", "Exits: west", "[200/200hp 100/100mana 100/100mv Room: <#12> ] >"]
            if cmd == "west":
                self.db.update_character_vitals(room_vnum=11, room_key=r_nestor)
                return ["Nestor's Shop", "Exits: east south", "[200/200hp 100/100mana 100/100mv Room: <#11> ] >"]
            if cmd == "south":
                self.db.update_character_vitals(room_vnum=13, room_key=r_bank)
                return ["Bank of Knat", "Exits: north", "[200/200hp 100/100mana 100/100mv Room: <#13> ] >"]
            if cmd == "buy trinket":
                return ["Nestor tells you, 'You cannot carry such a cursed trinket!'"]
            if cmd.startswith("buy "):
                return [f"You buy {cmd[4:]}."]
            if cmd == "open book" or cmd.startswith("read book") or cmd == "look book":
                return ["The Book of the lands reveals safe roads across Knat."]
            return ["Ok."]

        stack = self._build_stack(transport)
        res = asyncio.run(stack["knat"].run_knat_shopping(mapper=stack["mapper"]))

        cats = [p["category"] for p in res["purchased"]]
        self.assertEqual(cats[:5], ["heal_scroll"] * 5)
        self.assertIn("book_of_the_lands", cats)
        self.assertIn("food", cats)
        self.assertIn("water", cats)
        self.assertNotIn("loadout", cats)
        self.assertEqual(res["heal_stock"], 5)
        self.assertGreaterEqual(res["gold_after"], 50)
        self.assertEqual(res["gold_after"], 124)

        # With more gold (e.g. 220g) and heal_stock >= 5, loadout upgrade IS purchased & equipped
        self.db.update_character_vitals(gold=220)
        res2 = asyncio.run(stack["knat"].run_knat_shopping(mapper=stack["mapper"]))
        self.assertTrue(any(p["category"] == "loadout" and "shirt" in p["item"] for p in res2["purchased"]))
        self.assertEqual(res2["gold_after"], 100)

        # Refused purchases never repeated more than 3 times
        self.db.update_character_vitals(room_vnum=11, room_key=r_nestor, gold=500)
        trinket_attempts = []
        for _ in range(5):
            r_ref = asyncio.run(
                stack["knat"]._attempt_shop_purchase(
                    item_name="a cursed trinket",
                    keyword="trinket",
                    price=90,
                    currency="gold",
                    category="loadout",
                    shop_room_key=r_nestor,
                    gold_floor=50,
                    max_refused=3,
                    mapper=stack["mapper"],
                )
            )
            trinket_attempts.append(r_ref)
        self.assertEqual(bought_cmds.count("buy trinket"), 3)
        self.assertEqual(trinket_attempts[3]["reason"], "max_refusals_reached:3")
        self.assertEqual(trinket_attempts[4]["reason"], "max_refusals_reached:3")

        # knat_report.txt generated with all required sections
        txt = self.report_path.read_text(encoding="utf-8")
        self.assertIn("Nestor", txt)
        self.assertIn("Borin", txt)
        self.assertIn("a scroll of wehesl", txt)
        self.assertIn("CHA=14", txt)
        self.assertIn("a guard breastplate", txt)
        self.assertIn("Current Heal Stock: 5", txt)
        self.assertIn("Budget Spent:", txt)

    def test_knat_purchase_requires_matching_handoff_and_never_retries_ambiguous_ack(self) -> None:
        room_key = self.db.upsert_room(32, "Nestor's Shop", "Knat", visited=True)
        self.db.update_character_vitals(
            char_name="Kaelen", class_name="Warrior", level=10,
            hp_cur=200, hp_max=200, gold=250, total_copper=25000,
            charisma=14, room_vnum=32, room_title="Nestor's Shop",
            room_area="Knat", room_key=room_key,
        )
        commands: list[str] = []

        async def ambiguous_transport(cmd: str) -> list[str]:
            commands.append(cmd)
            return ["Ok."]

        knat = self._build_stack(ambiguous_transport)["knat"]
        first = asyncio.run(
            knat._attempt_shop_purchase(
                item_name="a loaf of bread", keyword="bread", price=5,
                currency="gold", category="food", shop_room_key=room_key,
                gold_floor=50, max_refused=3,
            )
        )
        second = asyncio.run(
            knat._attempt_shop_purchase(
                item_name="a loaf of bread", keyword="bread", price=5,
                currency="gold", category="food", shop_room_key=room_key,
                gold_floor=50, max_refused=3,
            )
        )
        self.assertEqual(first["reason"], "ambiguous_purchase_confirmation")
        self.assertEqual(second["reason"], "ambiguous_purchase_requires_reconciliation")
        self.assertEqual(commands, ["buy bread"])
        self.assertEqual(self.db.get_character_state()["gold"], 250)
        self.assertEqual(self.db.get_knat_budget_logs()[-1]["status"], "ambiguous")

        # A matching shopkeeper handoff is valid purchase evidence.
        async def handoff_transport(cmd: str) -> list[str]:
            commands.append(cmd)
            return ["Nestor hands you a waterskin for 2 copper."]

        knat2 = self._build_stack(handoff_transport)["knat"]
        bought = asyncio.run(
            knat2._attempt_shop_purchase(
                item_name="a waterskin", keyword="waterskin", price=2,
                currency="copper", category="water", shop_room_key=room_key,
                gold_floor=50, max_refused=3,
            )
        )
        self.assertTrue(bought["bought"])
        self.assertEqual(commands[-1], "buy waterskin")
        self.assertEqual(self.db.get_character_state()["total_copper"], 24998)

    def test_chest_room_reference_to_smithy_is_not_catalogued_as_blacksmith_or_shop(self) -> None:
        room_key = self.db.upsert_room(
            27,
            "Plain Underground Room, before the Smithy",
            "Knat",
            description="A small iron chest sits here. Smoke drifts from the Smithy to the northeast.",
            visited=True,
        )
        self.db.update_character_vitals(
            char_name="Kaelen", class_name="Warrior", level=1,
            hp_cur=200, hp_max=200, room_key=room_key, room_vnum=27,
            room_title="Plain Underground Room, before the Smithy", room_area="Knat",
        )
        async def transport(_cmd: str) -> list[str]:
            return ["Ok."]

        stack = self._build_stack(transport)

        result = asyncio.run(
            stack["knat"]._inspect_knat_room(
                room_key,
                lines=[
                    "Plain Underground Room, before the Smithy",
                    "A small iron chest sits here. Smoke drifts from the Smithy to the northeast.",
                    "Exits: northeast southwest",
                ],
                start_hp=200,
            )
        )

        self.assertNotIn("blacksmith", result.get("entities", []))
        self.assertFalse(any(str(x).startswith("shop:") for x in result.get("entities", [])))
        self.assertEqual(
            self.db.conn.execute(
                "SELECT COUNT(*) FROM knat_entities WHERE room_key = ? AND role IN ('blacksmith', 'shop')",
                (room_key,),
            ).fetchone()[0],
            0,
        )
        self.assertEqual(
            self.db.conn.execute("SELECT COUNT(*) FROM shops WHERE room_key = ?", (room_key,)).fetchone()[0],
            0,
        )

    def test_stale_before_smithy_entities_are_ignored_but_entity_linked_knat_shops_are_used(self) -> None:
        stale_room = self.db.upsert_room(
            28,
            "Plain Underground Room, before the Smithy",
            "Knat",
            description="A chest sits here. Smoke drifts from the Smithy to the northeast.",
            visited=True,
        )
        self.db.upsert_knat_entity(
            entity_key=f"blacksmith::{stale_room}", name="A Chest Room",
            role="blacksmith", room_key=stale_room, room_vnum=28,
        )
        self.db.upsert_knat_entity(
            entity_key=f"shop::{stale_room}", name="Chest Room Shop",
            role="shop", room_key=stale_room, room_vnum=28,
        )
        stale_shop = self.db.upsert_shop(
            "Chest Room Shop", stale_room, 28, "Knat", "stale chest-room stock",
        )
        self.db.upsert_shop_item(
            stale_shop, "a scroll reading 'wehesl'", 50, "silver", 1, "1", "50 silver wehesl",
        )
        self.db.set_kv("knat_survey_done", True)

        async def transport(_cmd: str) -> list[str]:
            return ["Ok."]

        knat = self._build_stack(transport)["knat"]
        self.assertIsNone(knat.get_knat_hub_room("blacksmith"))
        self.assertFalse(knat.needs_knat_shopping())

        smithy_room = self.db.upsert_room(
            29, "Borin's Forge", "Knat",
            description="Borin the blacksmith works at the forge.",
            mobs_seen=["Borin the Blacksmith stands here."], visited=True,
        )
        self.db.upsert_knat_entity(
            entity_key=f"blacksmith::{smithy_room}", name="Borin",
            role="blacksmith", room_key=smithy_room, room_vnum=29,
        )
        shop_room = self.db.upsert_room(
            30, "Nestor's Curios", "Unknown Area",
            description="Nestor welcomes customers.", mobs_seen=["Nestor the shopkeeper stands here."],
            visited=True,
        )
        self.db.upsert_knat_entity(
            entity_key=f"shop::{shop_room}::nestor", name="Nestor",
            role="shop", room_key=shop_room, room_vnum=30,
        )
        actual_shop = self.db.upsert_shop(
            "Nestor", shop_room, 30, "Unknown Area", "surveyed Nestor stock",
        )
        self.db.upsert_shop_item(
            actual_shop, "a scroll reading 'wehesl'", 15, "gold", 1, "unlimited", "15 gold wehesl",
        )
        self.assertEqual(knat.get_knat_hub_room("blacksmith"), smithy_room)
        self.assertTrue(knat.needs_knat_shopping())
        offers = knat._get_knat_shop_rows()
        self.assertEqual(len(offers), 1)
        self.assertEqual(offers[0]["room_key"], shop_room)
        self.assertEqual(offers[0]["shopkeeper"], "Nestor")

    def test_theodore_dobbins_is_catalogued_as_a_wandering_shopkeeper(self) -> None:
        room_key = self.db.upsert_room(
            31,
            "Knat Market Square",
            "Knat",
            description="Theodore Dobbins wanders through the market.",
            mobs_seen=["Theodore Dobbins strolls past."],
            visited=True,
        )
        self.db.update_character_vitals(
            char_name="Kaelen",
            class_name="Warrior",
            level=10,
            hp_cur=200,
            hp_max=200,
            charisma=14,
            gold=300,
            room_vnum=31,
            room_title="Knat Market Square",
            room_area="Knat",
            room_key=room_key,
        )
        commands: list[str] = []

        async def transport(cmd: str) -> list[str]:
            commands.append(cmd)
            if cmd == "list":
                return [
                    "[Lv Price] Item",
                    "[ 1 1 copper] (unlimited) a loaf of bread",
                    "[ 1 2 copper] (unlimited) a waterskin",
                ]
            return ["Ok."]

        knat = self._build_stack(transport)["knat"]
        result = asyncio.run(
            knat._inspect_knat_room(
                room_key,
                lines=["Theodore Dobbins strolls past."],
                start_hp=200,
            )
        )

        self.assertIn("list", commands)
        self.assertIn("theodore_dobbins", result["entities"])
        self.assertIn("shop:Theodore Dobbins", result["entities"])
        shop = self.db.conn.execute(
            "SELECT shopkeeper, room_key FROM shops WHERE room_key = ?",
            (room_key,),
        ).fetchone()
        self.assertIsNotNone(shop)
        self.assertEqual(shop["shopkeeper"], "Theodore Dobbins")
        items = self.db.conn.execute(
            "SELECT item_name FROM shop_items"
        ).fetchall()
        self.assertEqual({row["item_name"] for row in items}, {"a loaf of bread", "a waterskin"})

    def test_blacksmith_only_room_is_catalogued_as_a_weapon_shop(self) -> None:
        room_key = self.db.upsert_room(
            21,
            "Borin the Blacksmith",
            "Knat",
            description="Borin hammers weapons at a hot forge.",
            mobs_seen=["Borin the Blacksmith stands here."],
            visited=True,
        )
        self.db.update_character_vitals(
            char_name="Kaelen",
            class_name="Warrior",
            level=10,
            hp_cur=200,
            hp_max=200,
            charisma=14,
            gold=300,
            room_vnum=21,
            room_title="Borin the Blacksmith",
            room_area="Knat",
            room_key=room_key,
        )
        commands: list[str] = []

        async def transport(cmd: str) -> list[str]:
            commands.append(cmd)
            if cmd == "list":
                return ["[Lv Price] Item", "[ 5 120 gold] (unlimited) a balanced steel longsword"]
            return ["Ok."]

        stack = self._build_stack(transport)
        self.db.set_kv("knat_shopping_done", True)
        result = asyncio.run(
            stack["knat"]._inspect_knat_room(
                room_key,
                lines=["Borin the Blacksmith stands here.", "Borin hammers weapons at a hot forge."],
                start_hp=200,
            )
        )

        self.assertIn("list", commands)
        self.assertFalse(self.db.get_kv("knat_shopping_done"))
        self.assertTrue(any(str(x).startswith("shop:") for x in result["entities"]))
        rows = self.db.conn.execute(
            "SELECT si.item_name, s.shopkeeper FROM shop_items si JOIN shops s ON s.shop_key = si.shop_key"
        ).fetchall()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["item_name"], "a balanced steel longsword")
        self.assertIn("Borin the Blacksmith", rows[0]["shopkeeper"])

    def test_weaponsmith_only_room_is_catalogued_as_a_shop(self) -> None:
        room_key = self.db.upsert_room(
            24,
            "Thrain the Weaponsmith",
            "Knat",
            description="Thrain forges blades and spearheads.",
            mobs_seen=["Thrain the Weaponsmith stands here."],
            visited=True,
        )
        self.db.update_character_vitals(
            char_name="Kaelen",
            class_name="Warrior",
            level=10,
            hp_cur=200,
            hp_max=200,
            charisma=14,
            gold=300,
            room_vnum=24,
            room_title="Thrain the Weaponsmith",
            room_area="Knat",
            room_key=room_key,
        )
        commands: list[str] = []

        async def transport(cmd: str) -> list[str]:
            commands.append(cmd)
            if cmd == "list":
                return ["[Lv Price] Item", "[ 7 90 gold] a tempered spear"]
            return ["Ok."]

        stack = self._build_stack(transport)
        result = asyncio.run(
            stack["knat"]._inspect_knat_room(
                room_key,
                lines=["Thrain the Weaponsmith stands here.", "Thrain forges blades and spearheads."],
                start_hp=200,
            )
        )

        self.assertIn("list", commands)
        self.assertTrue(any(str(x).startswith("shop:") for x in result["entities"]))
        self.assertEqual(
            self.db.conn.execute("SELECT COUNT(*) FROM shop_items").fetchone()[0],
            1,
        )

    def test_shop_upsert_refreshes_area_and_room_metadata(self) -> None:
        room_key = self.db.upsert_room(26, "Knat Smithy", "Temple of Knat", visited=True)
        shop_key = self.db.upsert_shop("Borin", room_key, None, None, "old list")
        self.db.upsert_shop("Borin", room_key, 26, "Temple of Knat", "updated list")
        row = self.db.conn.execute(
            "SELECT room_key, room_vnum, area, raw_list_text FROM shops WHERE shop_key = ?",
            (shop_key,),
        ).fetchone()
        self.assertEqual(row["room_key"], room_key)
        self.assertEqual(row["room_vnum"], 26)
        self.assertEqual(row["area"], "Temple of Knat")
        self.assertEqual(row["raw_list_text"], "updated list")

    def test_planner_schedules_knat_shopping_once_after_shop_survey(self) -> None:
        room_key = self.db.upsert_room(22, "Knat Square", "Knat", visited=True)
        shop_key = self.db.upsert_shop("Borin", room_key, 22, "Unknown Area", "list")
        self.db.upsert_knat_entity(
            entity_key=f"shop::{room_key}::borin",
            name="Borin",
            role="shop",
            room_key=room_key,
            room_vnum=22,
            details={"shop_key": shop_key},
        )
        self.db.upsert_shop_item(
            shop_key,
            "a balanced steel longsword",
            120,
            "gold",
            5,
            "unlimited",
            "[5 120 gold] a balanced steel longsword",
        )
        self.db.set_kv("knat_survey_done", True)
        self.db.set_kv("knat_shopping_done", False)
        self.db.update_character_vitals(
            char_name="Kaelen",
            class_name="Warrior",
            level=10,
            hp_cur=200,
            hp_max=200,
            resource_type="mana",
            resource_cur=100,
            resource_max=100,
            mv_cur=150,
            mv_max=150,
            practice_points=0,
            train_points=0,
            inventory_count=0,
            carrying_max=20,
            gold=300,
            room_vnum=22,
            room_title="Knat Square",
            room_area="Knat",
            room_key=room_key,
        )
        async def transport(_cmd: str) -> list[str]:
            return ["Ok."]

        stack = self._build_stack(transport)
        stack["sup"].needs_restock = lambda: None

        plan = stack["planner"].plan_next_task(self.db.get_character_state())
        self.assertEqual(plan.task_type, "survey")
        self.assertEqual(plan.metadata.get("action"), "knat_shopping")

        result = asyncio.run(stack["knat"].run_knat_shopping(mapper=stack["mapper"]))
        self.assertEqual(result["purchased"], [])
        self.assertTrue(self.db.get_kv("knat_shopping_done"))
        self.assertFalse(stack["knat"].needs_knat_shopping())

    def test_missing_heal_shop_does_not_block_known_weapon_upgrade(self) -> None:
        room_key = self.db.upsert_room(25, "Borin's Forge", "Knat", visited=True)
        shop_key = self.db.upsert_shop("Borin", room_key, 25, "Knat", "list")
        self.db.upsert_shop_item(
            shop_key,
            "a balanced steel longsword",
            90,
            "gold",
            7,
            "unlimited",
            "[7 90 gold] a balanced steel longsword",
        )
        self.db.set_kv("knat_survey_done", True)
        self.db.update_character_vitals(
            char_name="Kaelen",
            class_name="Warrior",
            level=10,
            hp_cur=200,
            hp_max=200,
            charisma=14,
            gold=300,
            room_vnum=25,
            room_title="Borin's Forge",
            room_area="Knat",
            room_key=room_key,
        )
        async def transport(_cmd: str) -> list[str]:
            return ["Ok."]

        stack = self._build_stack(transport)
        stack["eq"].best_known_loadout = lambda *_args, **_kwargs: {
            "wield": {
                "item_key": "balanced_steel_longsword",
                "name": "a balanced steel longsword",
                "score": 10.0,
            }
        }

        async def confirm_purchase(**_kwargs):
            return {"bought": True, "reason": "ok"}

        async def identify(*_args, **_kwargs):
            return {"identified": True}

        async def equip(*_args, **_kwargs):
            return {"equipped": True}

        stack["knat"]._attempt_shop_purchase = confirm_purchase
        stack["eq"].identify_item = identify
        stack["eq"].equip_if_upgrade = equip

        result = asyncio.run(stack["knat"].run_knat_shopping(mapper=stack["mapper"]))
        self.assertTrue(any(x["category"] == "loadout" for x in result["purchased"]))
        self.assertTrue(result["purchased"][0]["equipped"])
        self.assertEqual(result["heal_stock"], 0)

    def test_knat_shopping_retries_incomplete_attempt_after_cooldown(self) -> None:
        room_key = self.db.upsert_room(23, "Nestor's Shop", "Knat", visited=True)
        shop_key = self.db.upsert_shop("Nestor", room_key, 23, "Knat", "list")
        self.db.upsert_shop_item(
            shop_key,
            "a scroll of wehesl",
            15,
            "gold",
            1,
            "unlimited",
            "[1 15 gold] a scroll of wehesl",
        )
        self.db.set_kv("knat_survey_done", True)
        self.db.update_character_vitals(
            char_name="Kaelen",
            class_name="Warrior",
            level=10,
            hp_cur=200,
            hp_max=200,
            charisma=14,
            gold=10,
            room_vnum=23,
            room_title="Nestor's Shop",
            room_area="Knat",
            room_key=room_key,
        )
        async def transport(_cmd: str) -> list[str]:
            return ["Ok."]

        stack = self._build_stack(transport)

        async def refuse_purchase(**_kwargs):
            return {"bought": False, "reason": "insufficient_gold"}

        async def no_bank_funds(*_args, **_kwargs):
            return {"ok": False, "reason": "no_verified_bank"}

        stack["knat"]._attempt_shop_purchase = refuse_purchase
        stack["knat"].ensure_bank_funds = no_bank_funds

        self.assertTrue(stack["knat"].needs_knat_shopping())
        result = asyncio.run(stack["knat"].run_knat_shopping(mapper=stack["mapper"]))
        self.assertTrue(any(x["category"] == "heal_scroll" for x in result["skipped"]))
        self.assertFalse(self.db.get_kv("knat_shopping_done"))
        self.assertFalse(stack["knat"].needs_knat_shopping())

        self.clock.advance(1801)
        self.assertTrue(stack["knat"].needs_knat_shopping())

    def test_knat_blacksmith_does_not_clear_repair_flag_on_unconfirmed_response(self) -> None:
        r_smith = self.db.upsert_room(12, "Knat Armory", "Knat", visited=True)
        self.db.upsert_knat_entity(
            entity_key="blacksmith::12",
            name="Borin",
            role="blacksmith",
            room_key=r_smith,
            room_vnum=12,
        )
        self.db.set_kv("repair_needed", True)
        self.db.set_kv("repair_severe", True)
        self.db.update_character_vitals(
            char_name="Kaelen",
            class_name="Warrior",
            level=10,
            hp_cur=200,
            hp_max=200,
            room_vnum=12,
            room_title="Knat Armory",
            room_area="Knat",
            room_key=r_smith,
        )

        async def transport(cmd: str) -> list[str]:
            if cmd == "repair all":
                return ["Ok."]
            return ["Ok."]

        stack = self._build_stack(transport)
        result = asyncio.run(stack["knat"].visit_knat_service("blacksmith", mapper=stack["mapper"]))

        self.assertFalse(result["ok"])
        self.assertTrue(self.db.get_kv("repair_needed"))
        self.assertTrue(self.db.get_kv("repair_severe"))

    def test_knat_hub_services_via_orchestrator_and_brain(self) -> None:
        r_sq = self.db.upsert_room(10, "Knat Square", "Knat", visited=True)
        r_smith = self.db.upsert_room(12, "Knat Armory", "Knat", visited=True)
        self.db.upsert_room_exit(r_sq, "east", to_room_key=r_smith, to_vnum=12, verified=True)
        self.db.upsert_room_exit(r_smith, "west", to_room_key=r_sq, to_vnum=10, verified=True)
        self.db.upsert_knat_entity(
            entity_key="blacksmith::12",
            name="Borin",
            role="blacksmith",
            room_key=r_smith,
            room_vnum=12,
        )
        self.db.set_kv("knat_survey_done", True)
        self.db.set_kv("repair_needed", True)
        self.db.update_character_vitals(
            char_name="Kaelen",
            class_name="Warrior",
            level=10,
            hp_cur=200,
            hp_max=200,
            room_vnum=10,
            room_title="Knat Square",
            room_area="Knat",
            room_key=r_sq,
            gold=100,
        )

        cmds: list[str] = []

        async def transport(cmd: str) -> list[str]:
            cmds.append(cmd)
            if cmd == "east":
                self.db.update_character_vitals(room_vnum=12, room_key=r_smith)
                return ["Knat Armory", "Exits: west", "[200/200hp 100/100mana 100/100mv Room: <#12> ] >"]
            if cmd == "repair all":
                return ["Borin repairs your armor."]
            return ["Ok."]

        brain = BotBrain(config=self.config, clock=self.clock)
        self.assertIsNotNone(brain.ladder)
        self.assertIsNotNone(brain.knat_survey)
        brain.db.close()

        stack = self._build_stack(transport)
        orch = BotOrchestrator(
            db=self.db,
            gate=stack["gate"],
            survival=stack["surv"],
            combat=stack["combat"],
            skills=stack["sk"],
            equipment=stack["eq"],
            mapper=stack["mapper"],
            catalogue=stack["cat"],
            planner=stack["planner"],
            learning=stack["learn"],
            supplies=stack["sup"],
            ladder=stack["ladder"],
            knat_survey=stack["knat"],
            clock=self.clock,
        )
        orch.start("#botstart")
        step_res = asyncio.run(orch.step_once())
        self.assertEqual(step_res["task"], "survey")
        self.assertIn("repair all", cmds)
        self.assertFalse(bool(self.db.get_kv("repair_needed")))


if __name__ == "__main__":
    unittest.main()
