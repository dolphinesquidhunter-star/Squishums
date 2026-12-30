from __future__ import annotations

import asyncio
import math
import tempfile
import unittest
from pathlib import Path

from dod_bot_pkg.bosses import BossEngine
from dod_bot_pkg.catalogue import CatalogueManager
from dod_bot_pkg.combat import CombatActionSpec, CombatEngine
from dod_bot_pkg.command_gate import CommandGate
from dod_bot_pkg.config import BotConfig
from dod_bot_pkg.db import BotDatabase
from dod_bot_pkg.equipment import EquipmentManager
from dod_bot_pkg.mapper import WorldMapper, find_shortest_path
from dod_bot_pkg.parser import StreamParser, parse_corpse_contents, strip_item_flags
from dod_bot_pkg.planner import TaskPlanner
from dod_bot_pkg.quests import QuestManager
from dod_bot_pkg.skills import SkillsManager
from dod_bot_pkg.supplies import SuppliesManager
from dod_bot_pkg.survival import SurvivalPlanner


class FakeClock:
    def __init__(self, start: float = 100.0) -> None:
        self.t = start

    def __call__(self) -> float:
        return self.t

    def advance(self, dt: float) -> float:
        self.t += dt
        return self.t


class TestHobgoblinKeepFeatureSetA(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = str(Path(self._tmp.name) / "keep.db")
        self.clock = FakeClock(1000.0)
        self.db = BotDatabase(self.db_path)

        # Build Hobgoblin Keep layout
        self.r_courtyard = self.db.upsert_room(
            1607, "Northern Outer Courtyard", "Hobgoblin Keep", visited=True
        )
        self.r_hall = self.db.upsert_room(
            1689, "Keep Hallway", "Hobgoblin Keep", visited=True
        )
        self.r_gorstal = self.db.upsert_room(
            1707, "Gorstal's Quarters", "Hobgoblin Keep", visited=True
        )
        self.r_yigos = self.db.upsert_room(
            1734, "Yigos's Chamber", "Hobgoblin Keep", mobs_seen=["Yigos"], visited=True
        )
        self.r_ankheg = self.db.upsert_room(
            1735, "Dark Burrow", "Hobgoblin Keep", visited=False
        )

        self.db.upsert_room_exit(
            self.r_courtyard, "north", to_room_key=self.r_hall, to_vnum=1689, verified=True
        )
        self.db.upsert_room_exit(
            self.r_hall, "south", to_room_key=self.r_courtyard, to_vnum=1607, verified=True
        )
        self.db.upsert_room_exit(
            self.r_hall,
            "west",
            to_room_key=self.r_gorstal,
            to_vnum=1707,
            door_name="door",
            is_closed=True,
            verified=True,
        )
        self.db.upsert_room_exit(
            self.r_gorstal,
            "east",
            to_room_key=self.r_hall,
            to_vnum=1689,
            door_name="door",
            is_closed=True,
            verified=True,
        )
        self.db.upsert_room_exit(
            self.r_hall,
            "north",
            to_room_key=self.r_yigos,
            to_vnum=1734,
            door_name="iron door",
            is_closed=True,
            is_locked=True,
            verified=True,
        )
        self.db.upsert_room_exit(
            self.r_yigos, "south", to_room_key=self.r_hall, to_vnum=1689, verified=True
        )
        self.db.upsert_room_exit(
            self.r_yigos, "east", to_room_key=self.r_ankheg, to_vnum=1735, verified=True
        )
        self.db.upsert_room_exit(
            self.r_ankheg, "west", to_room_key=self.r_yigos, to_vnum=1734, verified=True
        )

        self.db.set_kv("recall_room_key", self.r_courtyard)
        self.db.update_character_vitals(
            char_name="Kaelen",
            class_name="Warrior",
            level=5,
            hp_cur=120,
            hp_max=120,
            resource_type="mana",
            resource_cur=100,
            resource_max=100,
            mv_cur=120,
            mv_max=120,
            room_vnum=1607,
            room_title="Northern Outer Courtyard",
            room_area="Hobgoblin Keep",
            room_key=self.r_courtyard,
            practice_points=0,
        )

    def tearDown(self) -> None:
        self.db.close()
        self._tmp.cleanup()

    def test_orc_thief_sneaking_presence_and_magical_drop(self) -> None:
        gate = CommandGate(self.db, lambda _c: asyncio.sleep(0, result=[]))
        surv = SurvivalPlanner(self.db, gate, clock=self.clock)
        cat = CatalogueManager(self.db, gate, surv, clock=self.clock)
        combat = CombatEngine(self.db, gate, surv, cat, clock=self.clock)

        combat.feed_line("An orc thief is sneaking around here.")
        self.assertIsNone(combat.active_fight)
        spawns = self.db.conn.execute(
            "SELECT * FROM mob_spawns WHERE LOWER(mob_name) LIKE '%orc thief%'"
        ).fetchall()
        self.assertGreaterEqual(len(spawns), 1)
        self.assertEqual(spawns[0]["room_vnum"], 1607)

        cat.process_game_lines(
            [
                "orc thief is DEAD!!",
                "You receive 180 experience points.",
                "The corpse of orc thief holds: (Magical) an orc's ring, 12 copper coins.",
            ],
            room_key=self.r_courtyard,
        )
        clean, flags = strip_item_flags("(Magical) an orc's ring")
        self.assertEqual(clean, "an orc's ring")
        self.assertIn("Magical", flags)

        sources = self.db.get_gear_sources("orc thief")
        ring_src = next(s for s in sources if "orc's ring" in s["item_name"].lower())
        self.assertEqual(int(ring_src["verified"]), 1)

        items = self.db.find_items_by_name_or_keyword("orc's ring")
        self.assertGreaterEqual(len(items), 1)
        self.assertIn("magical", (items[0].get("special_properties") or "").lower())

    def test_gorstal_corpse_multiline_loot_key_protection_cooking_and_respawn(self) -> None:
        sent: list[str] = []

        async def fake_transport(cmd: str) -> list[str]:
            sent.append(cmd)
            if cmd.startswith("get all corpse"):
                return [
                    "You get a black key from the corpse of Gorstal.",
                    "You get (Magical) a hobgoblin's ring from the corpse of Gorstal.",
                    "You get (Magical) an iron helmet from the corpse of Gorstal.",
                    "You get (Magical) a thorn whip from the corpse of Gorstal.",
                    "You get an iron buckler from the corpse of Gorstal.",
                ]
            if cmd.startswith("examine ") or cmd.startswith("compare "):
                return ["It can be worn; nothing unusual."]
            if cmd.startswith("wear ") or cmd.startswith("wield "):
                return [f"Ok, {cmd}."]
            return []

        gate = CommandGate(self.db, fake_transport)
        surv = SurvivalPlanner(self.db, gate, clock=self.clock)
        cat = CatalogueManager(self.db, gate, surv, clock=self.clock)
        eq = EquipmentManager(self.db, gate, surv, cat)
        combat = CombatEngine(self.db, gate, surv, cat, clock=self.clock)

        # Gorstal room description line is NOT aggro
        combat.feed_line("Gorstal stands here, ready to attack.")
        self.assertIsNone(combat.active_fight)

        # Multi-line corpse contents + body part cooking source + respawn time tracking
        self.db.update_character_vitals(
            room_key=self.r_gorstal, room_vnum=1707, room_title="Gorstal's Quarters"
        )
        cat.process_game_lines(
            [
                "Gorstal is DEAD!!",
                "Gorstal's head is sliced from his dead body.",
                "You receive 550 experience points.",
                "The corpse of Gorstal holds:",
                "  a black key",
                "  (Magical) a hobgoblin's ring",
                "  (Magical) an iron helmet",
                "  (Magical) a thorn whip",
                "  an iron buckler",
            ],
            room_key=self.r_gorstal,
        )

        # Cooking source recorded
        cooks = self.db.get_cooking_sources("Gorstal")
        self.assertTrue(any(c["body_part"] == "head" for c in cooks))

        # Respawn tracking: advance clock 300s and see Gorstal again
        self.clock.advance(300.0)
        cat.process_game_lines(["Gorstal stands here, ready to attack."], room_key=self.r_gorstal)
        respawns = self.db.get_mob_respawns("Gorstal")
        self.assertEqual(len(respawns), 1)
        self.assertAlmostEqual(float(respawns[0]["avg_respawn_sec"]), 300.0, delta=1.0)

        # Help verifies whip skill for Warrior, allowing seeded pre-ID weapon after examine/compare
        self.db.upsert_help_topic(
            "WHIP", 0, ["WHIP"], "WHIP", "Whip weapon skill for Warriors.", "Whip weapon skill for Warriors."
        )
        res = asyncio.run(eq.loot_corpse_all(mob_name="Gorstal", room_key=self.r_gorstal))
        self.assertEqual(sent[0], "get all corpse")
        self.assertIn("a black key", res["kept_keys"])
        self.assertTrue(self.db.is_item_kept("a black key"))
        self.assertTrue(eq._is_protected_item("a black key"))
        # Preserve all five historical drops as advisory references, never as verified sources.
        g_srcs = [
            row for row in cat.get_reference_gear_sources()
            if str(row.get("source_name") or "").lower() == "gorstal"
        ]
        self.assertEqual(len(g_srcs), 5)
        self.assertTrue(all(row["verification_status"] == "not_live_verified" for row in g_srcs))
        self.assertTrue(all(row["executable"] is False for row in g_srcs))

    def test_pre_id_wear_rules_seeded_vs_unseeded_and_weapon_skill(self) -> None:
        gate = CommandGate(self.db, lambda _c: asyncio.sleep(0, result=[]))
        surv = SurvivalPlanner(self.db, gate, clock=self.clock)
        cat = CatalogueManager(self.db, gate, surv, clock=self.clock)
        eq = EquipmentManager(self.db, gate, surv, cat)

        # Unseeded unidentified item is ALWAYS refused & queued for identify
        unseeded_key = cat.log_item_encounter("a glowing mystery cloak", source="corpse", origin_mob="orc guard")
        unseeded = self.db.get_item_with_stats(unseeded_key)
        ok_u, why_u = eq.can_wear_before_identify(
            unseeded, examine_lines=["It is worn about the body."]
        )
        self.assertFalse(ok_u)
        self.assertEqual(why_u, "unidentified_non_seeded_source")
        self.assertTrue(any(q["item_key"] == unseeded_key for q in self.db.get_pending_identify_queue()))

        # Seeded weapon (a thorn whip from Gorstal) without help whip fails
        whip_key = cat.log_item_encounter("a thorn whip", source="corpse", origin_mob="Gorstal")
        whip = self.db.get_item_with_stats(whip_key)
        ok_no_help, why_no_help = eq.can_wear_before_identify(
            whip, examine_lines=["Weapon type: whip, wieldable."]
        )
        self.assertFalse(ok_no_help)
        self.assertIn("weapon_skill_help_missing", why_no_help)

        # With help verifying whip skill for Warrior, pre-ID wear is allowed
        self.db.upsert_help_topic(
            "WHIP", 0, ["WHIP"], "WHIP", "Whip proficiency usable by Warrior.", "Whip proficiency usable by Warrior."
        )
        ok_w, _ = eq.can_wear_before_identify(
            whip, examine_lines=["Weapon type: whip, wieldable."], compare_lines=["Looks comparable."]
        )
        self.assertTrue(ok_w)

        # Cursed examine line on seeded item is refused and flagged
        ok_cursed, why_cursed = eq.can_wear_before_identify(
            whip, examine_lines=["Wieldable whip. It is cursed and nodrop!"]
        )
        self.assertFalse(ok_cursed)
        self.assertIn("cursed", why_cursed)

    def test_keep_ladder_gates_and_per_class_adaptation(self) -> None:
        gate = CommandGate(self.db, lambda _c: asyncio.sleep(0, result=[]))
        surv = SurvivalPlanner(self.db, gate, clock=self.clock)
        skills = SkillsManager(self.db, gate, surv)
        cat = CatalogueManager(self.db, gate, surv, clock=self.clock)
        combat = CombatEngine(self.db, gate, surv, cat, clock=self.clock)
        eq = EquipmentManager(self.db, gate, surv, cat)
        bosses = BossEngine(self.db, gate, surv, skills=skills, clock=self.clock)
        quests = QuestManager(self.db, gate, surv, catalogue=cat)
        planner = TaskPlanner(
            self.db, surv, combat, skills, eq, quests=quests, bosses=bosses, catalogue=cat
        )

        # Starter quest targeting Yigos at Lv 5 -> planner chooses orc thief first!
        self.db.upsert_quest_record(
            "Slay Yigos",
            "Find and slay Yigos in Hobgoblin Keep",
            status="pending",
            objective_type="slay",
            target_mob="Yigos",
            target_area="Hobgoblin Keep",
            source_type="starter",
        )
        self.db.upsert_skill("Warrior", "skill", 1, "cure light", 80)  # heal available
        self.db.upsert_character_skill(
            char_name="Kaelen", class_name="Warrior", skill_type="skill",
            skill_name="cure light", unlocked_level=1, current_pct=80, adept_pct=80, category="survival",
        )

        task_lv5 = planner.plan_next_task(self.db.get_character_state())
        self.assertEqual(task_lv5.task_type, "hunting")
        self.assertEqual(task_lv5.target, "orc thief")

        # Never attack Gorstal below gate (7)
        self.assertFalse(bosses.can_attempt_keep_mob("Gorstal")["allowed"])
        self.db.set_kv("active_hunt_target", "Gorstal")
        self.db.update_quest_status("Slay Yigos", "blocked")
        task_gorstal_blocked = planner.plan_next_task(self.db.get_character_state())
        self.assertEqual(task_gorstal_blocked.target, "orc thief")

        # At Lv 7 without black key -> advances to Gorstal
        self.db.update_quest_status("Slay Yigos", "pending")
        self.db.update_character_vitals(level=7, hp_cur=250, hp_max=250, resource_cur=150, resource_max=150)
        task_lv7 = planner.plan_next_task(self.db.get_character_state())
        self.assertEqual(task_lv7.target, "Gorstal")

        # Death at Lv 7 adapts Gorstal gate upward for Warrior
        bosses.record_fight_outcome(mob_name="Gorstal", outcome="death", room_key=self.r_gorstal)
        self.assertGreaterEqual(bosses.get_keep_ladder_gate("Gorstal", "Warrior"), 8)

    def test_black_key_door_unlock_closed_doors_and_blocked_exit(self) -> None:
        sent: list[str] = []

        async def fake_transport(cmd: str) -> list[str]:
            sent.append(cmd)
            if cmd == "open north":
                return ["It is locked."]
            if cmd == "unlock north":
                return ["*Click*"]
            if cmd == "open west":
                return ["You open the door."]
            if cmd == "east":
                self.db.update_character_vitals(room_vnum=1689)
                return ["Alas, you cannot go that way.", "[120/120hp 100/100mana 120/120mv Room: <#1689> ] >"]
            return ["You open the door."]

        gate = CommandGate(self.db, fake_transport)
        surv = SurvivalPlanner(self.db, gate, clock=self.clock)
        cat = CatalogueManager(self.db, gate, surv, clock=self.clock)
        mapper = WorldMapper(self.db, gate, mirror_to_mudlet=False, clock=self.clock, catalogue=cat)

        # Closed door (dir) parsing
        parser = StreamParser()
        evts = parser.feed_line("[Exits: (west) north east]")
        self.assertEqual(evts[0].kind, "room_exits")
        west_ex = next(e for e in evts[0].data["exits"] if e.direction == "west")
        self.assertTrue(west_ex.is_closed)

        # Blocked exit ("Alas, you cannot go that way.") never retried
        self.db.update_character_vitals(room_key=self.r_hall, room_vnum=1689)
        mapper.current_room_key = self.r_hall
        ok_east, _ = asyncio.run(mapper.step_move("east"))
        self.assertFalse(ok_east)
        hall_exits = {e["direction"]: e for e in self.db.get_room_exits(self.r_hall)}
        self.assertEqual(hall_exits["east"]["blocked_reason"], "cannot_go_that_way")

        # Keep a black key and unlock locked north door in Hobgoblin Keep (<= 3 tries)
        self.db.add_keep_item("a black key", reason="key", keyword="key")
        # Override open north second call to return "You open the door."
        calls_open = 0

        async def unlock_transport(cmd: str) -> list[str]:
            nonlocal calls_open
            sent.append(cmd)
            if cmd == "open north":
                calls_open += 1
                if calls_open == 1:
                    return ["It is locked."]
                return ["You open the door."]
            if cmd == "unlock north":
                return ["*Click*"]
            if cmd == "inventory":
                return ["a black key"]
            return ["Ok."]

        gate2 = CommandGate(self.db, unlock_transport)
        mapper2 = WorldMapper(self.db, gate2, mirror_to_mudlet=False, clock=self.clock, catalogue=cat)
        mapper2.current_room_key = self.r_hall
        res = asyncio.run(
            mapper2.find_and_open_locked_door_with_key(
                key_name="a black key", area="Hobgoblin Keep", max_tries_per_door=3
            )
        )
        self.assertTrue(res["opened"])
        self.assertEqual(res["direction"], "north")

    def test_adaptive_ankheg_farm_heals_noflee_xp_collapse_and_scarlet_embrace(self) -> None:
        sent: list[str] = []

        async def fake_transport(cmd: str) -> list[str]:
            sent.append(cmd)
            return ["Ok."]

        gate = CommandGate(self.db, fake_transport)
        surv = SurvivalPlanner(self.db, gate, clock=self.clock)
        skills = SkillsManager(self.db, gate, surv)
        cat = CatalogueManager(self.db, gate, surv, clock=self.clock)
        eq = EquipmentManager(self.db, gate, surv, cat)
        sup = SuppliesManager(self.db, gate, equipment=eq)
        bosses = BossEngine(self.db, gate, surv, skills=skills, supplies=sup, clock=self.clock)
        combat = CombatEngine(self.db, gate, surv, cat, bosses=bosses, clock=self.clock)

        # Supplies rule: non-Order or Lv < 10 prefers healing scrolls over Scarlet Embrace
        self.db.update_character_vitals(
            level=8, order_member=0, gold=100, hp_cur=180, hp_max=180, resource_cur=150, resource_max=150
        )
        self.db.upsert_consumable(
            item_key="scroll_wehesl",
            item_name="a scroll reading 'wehesl'",
            keyword="wehesl",
            item_type="scroll",
            role="healing",
            effects=["heal"],
            source_type="shop",
            source_name="Nestor",
            source_room_key=self.r_courtyard,
            price=15,
            count=0,
        )
        self.assertFalse(sup.can_use_scarlet_embrace()[0])
        restock = sup.needs_restock()
        self.assertIsNotNone(restock)
        self.assertTrue(any(p["item_key"] == "scroll_wehesl" for p in restock["preferred_items"]))
        self.assertFalse(any(p["item_key"] == "scarlet_embrace" for p in restock["preferred_items"]))

        # Become Order Lv >= 10 -> Scarlet Embrace becomes usable
        self.db.update_character_vitals(level=15, order_member=1)
        self.assertTrue(sup.can_use_scarlet_embrace()[0])

        # Ankheg adaptive farm checks (window 14..22, >=5 heals, 4x burst, buffs, full resource)
        self.db.upsert_mob("Ankheg", aggro=True, mob_level=17)
        self.db.upsert_mob_danger_stats(
            mob_name="Ankheg", danger_score=4.5, max_burst=40, avg_dpr=30.0, special_attacks=[], deaths=0, flees=0, is_boss=False
        )
        self.db.update_character_vitals(
            level=16, hp_cur=200, hp_max=200, resource_type="mana", resource_cur=150, resource_max=150
        )
        # Fewer than 5 heals -> blocked
        self.db.record_scroll_requirement(
            item_key="scroll_wehesl",
            item_name="a scroll reading 'wehesl'",
            character_name="Kaelen",
            min_int_seen=None,
            result="ok",
        )
        self.db.upsert_consumable(
            item_key="scroll_wehesl",
            item_name="a scroll reading 'wehesl'",
            keyword="wehesl",
            item_type="scroll",
            role="healing",
            effects=["heal"],
            count=3,
            identified=True,
        )
        rd_low_heals = bosses.evaluate_ankheg_farm_readiness()
        self.assertFalse(rd_low_heals["ready"])
        self.assertIn("heals_3_below_5", rd_low_heals["failed_checks"])

        # Stock up to 6 heals + baseline Ankheg XP -> farm cycle runs, never sends `flee`, stops on XP collapse
        self.db.upsert_consumable(
            item_key="scroll_wehesl",
            item_name="a scroll reading 'wehesl'",
            keyword="wehesl",
            item_type="scroll",
            role="healing",
            effects=["heal"],
            count=6,
            identified=True,
        )
        self.db.record_kill("Ankheg", self.r_ankheg, 1735, "Hobgoblin Keep", xp_gained=2000)
        self.db.record_kill("Ankheg", self.r_ankheg, 1735, "Hobgoblin Keep", xp_gained=1950)

        # Verify combat_step with allow_flee=False heals instead of sending `flee`
        self.db.update_character_vitals(hp_cur=20, hp_max=200, in_combat=1)
        combat._ensure_fight("Ankheg", "ankheg")
        c_step = asyncio.run(
            combat.run_combat_step("ankheg", [CombatActionSpec("kill {target}", "kill")], allow_flee=False)
        )
        self.assertNotIn("flee", sent)
        self.assertIn(c_step["outcome"], ("healed", "healed_instead_of_flee"))

        # Run full farm cycle only through mapper-confirmed entry/exit room transitions.
        self.db.upsert_room_exit(self.r_courtyard, "east", to_room_key=self.r_ankheg, to_vnum=1735, verified=True)
        self.db.upsert_room_exit(self.r_ankheg, "west", to_room_key=self.r_courtyard, to_vnum=1607, verified=True)
        self.db.update_character_vitals(
            hp_cur=200, hp_max=200, in_combat=0, room_key=self.r_courtyard,
            room_vnum=1607, room_area="Hobgoblin Keep",
        )

        class ConfirmingMapper:
            async def step_move(_self, direction: str) -> tuple[bool, str]:
                if direction == "east":
                    self.db.update_character_vitals(room_key=self.r_ankheg, room_vnum=1735)
                    return True, "entered"
                if direction == "west":
                    self.db.update_character_vitals(room_key=self.r_courtyard, room_vnum=1607)
                    return True, "exited"
                return False, "unknown_direction"

        xp_seq = [2000, 400]

        def fake_fight() -> dict[str, int | str]:
            xp = xp_seq.pop(0) if xp_seq else 400
            self.clock.advance(5.0)
            return {"outcome": "victory", "xp": xp, "hp_lost": 60, "heals_used": 1}

        farm_res = asyncio.run(
            bosses.run_ankheg_farm_cycle(
                combat_fn=fake_fight, mapper=ConfirmingMapper(),
                target_room_key=self.r_ankheg, max_kills=5,
            )
        )
        self.assertTrue(farm_res["ran"])
        self.assertEqual(farm_res["kills"], 2)
        self.assertEqual(farm_res["stop_reason"], "xp_collapsed_penalty")
        self.assertTrue(farm_res["variety_needed"])
        self.assertGreaterEqual(len(self.db.get_farm_stats("Ankheg")), 1)
        self.assertNotIn("flee", sent)


if __name__ == "__main__":
    unittest.main()
