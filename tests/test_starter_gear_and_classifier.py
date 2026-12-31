from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path

from dod_bot_pkg.brain import BotBrain
from dod_bot_pkg.command_gate import CommandGate
from dod_bot_pkg.config import BotConfig
from dod_bot_pkg.db import BotDatabase
from dod_bot_pkg.equipment import EquipmentManager, persist_starter_identify_facts
from dod_bot_pkg.orchestrator import BotOrchestrator
from dod_bot_pkg.parser import StreamParser, parse_container_contents
from dod_bot_pkg.survival import SurvivalPlanner


CHEST_1731_OUTPUT = [
    "a chest of armor contains:",
    "( 4) leather leggings",
    "( 4) a leather belt",
    "( 4) a necklace of protection",
    "( 4) a medallion of defense",
    "( 4) a pair of leather gloves",
    "( 4) a plain basinet",
    "( 4) a fine fur cloak",
    "( 4) a pair of soft leather boots",
    "( 4) an iron bracer",
    "( 4) a bracelet of defense",
    "( 4) The Visor of Hilorex",
    "( 4) an iron breastplate",
    "( 4) The eye of Hilorex",
]


class TestStarterChestAndSmithy(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = str(Path(self._tmp.name) / "test.db")
        self.db = BotDatabase(self.db_path)
        self.db.update_character_vitals(
            char_name="Moomo",
            class_name="Psionicist",
            race="Gnome",
            level=2,
            hp_cur=26,
            hp_max=26,
            resource_type="psi",
            resource_cur=282,
            resource_max=282,
            mv_cur=110,
            mv_max=110,
            room_vnum=1731,
            room_title="Armor Room",
            room_area="Academy of Hilorex",
            room_key="1731::Armor Room::Academy of Hilorex",
        )

    def tearDown(self) -> None:
        self.db.close()
        self._tmp.cleanup()

    def test_parse_container_contents_extracts_all_13_chest_items(self) -> None:
        parsed = parse_container_contents(CHEST_1731_OUTPUT)
        self.assertEqual(parsed["container"], "a chest of armor")
        self.assertEqual(len(parsed["items"]), 13)
        self.assertTrue(all(it["count"] == 4 for it in parsed["items"]))
        self.assertEqual(parsed["items"][0]["name"], "leather leggings")
        self.assertEqual(parsed["items"][-1]["name"], "The eye of Hilorex")

    def test_starter_chest_transport_ok_refusal_is_not_recorded_as_acquired(self) -> None:
        sent: list[str] = []
        async def fake_transport(cmd: str) -> list[str]:
            sent.append(cmd)
            if cmd in {'look in ches', 'look in chest'}:
                return list(CHEST_1731_OUTPUT)
            if cmd.startswith('get '):
                return ['You cannot take that.']
            if cmd == 'equipment':
                return ['You are using:', 'Nothing.']
            return []
        gate = CommandGate(self.db, fake_transport)
        eq = EquipmentManager(self.db, gate, SurvivalPlanner(self.db, gate))
        result = asyncio.run(eq.run_starter_chest_step(container_keyword='ches'))
        self.assertTrue(result['chest_processed'])
        self.assertEqual(result['items_taken'], [])
        self.assertFalse(any(cmd.startswith('wear ') for cmd in sent))

    def test_supplied_starter_identify_facts_are_persisted_on_canonical_item(self) -> None:
        facts = {
            'leather leggings': ('legs', 3, 2, {}),
            'a leather belt': ('waist', 2, 2, {'constitution': 1}),
            'a necklace of protection': ('neck', 1, 2, {}),
            'a medallion of defense': ('neck', 1, 2, {}),
            'a pair of leather gloves': ('hands', 1, 2, {}),
            'a plain basinet': ('head', 2, 2, {'intelligence': 1}),
            'a fine fur cloak': ('about', 2, 1, {}),
            'a pair of soft leather boots': ('feet', 1, 3, {'moves': 100}),
            'a bracelet of defense': ('wrist', 2, 2, {}),
            'an iron bracer': ('wrist', 2, 2, {}),
            'an iron breastplate': ('body', 5, 2, {}),
            'the visor of hilorex': ('eyes', 1, 2, {'intelligence': 1, 'wisdom': 1}),
            'the eye of hilorex': ('light', 1, 0, {'save_vs_spell': -1}),
        }
        for name, (slot, weight, armor, stats) in facts.items():
            # Seed deliberately contradictory earlier observations for one
            # canonical item; the supplied identify facts must replace them.
            prior_stats = [('armor class', '99'), ('constitution', '-4')] if name == 'a leather belt' else None
            key = self.db.upsert_item(name=name, keywords=name, source='newbie chest', stats=prior_stats)
            self.assertTrue(persist_starter_identify_facts(self.db, key, name))
            row = self.db.get_item_with_stats(key)
            if name == 'a leather belt':
                self.assertNotIn(('armor class', '99'), row['stats'])
                self.assertNotIn(('constitution', '-4'), row['stats'])
            self.assertEqual(row['wear_location'], slot)
            self.assertEqual(row['weight'], weight)
            self.assertEqual(row['level'], 1)
            self.assertIn(('armor class', str(armor)), row['stats'])
            for stat, value in stats.items():
                self.assertIn((stat, str(value)), row['stats'])
        count = self.db.conn.execute('SELECT COUNT(*) FROM items').fetchone()[0]
        self.assertEqual(count, len(facts))
        gate = CommandGate(self.db, lambda cmd: asyncio.sleep(0, result=[]))
        manager = EquipmentManager(self.db, gate, SurvivalPlanner(self.db, gate))
        belt = next(item for item in self.db.find_items_by_name_or_keyword('a leather belt') if item['name'] == 'a leather belt')
        evaluation = manager.score_item(belt, class_name='Angel', level=2)
        self.assertTrue(evaluation.identified)
        self.assertTrue(evaluation.usable)
        self.assertGreater(evaluation.score, 0.0)
        self.assertIn('constitution', evaluation.breakdown)


    def test_starter_chest_takes_one_each_max_3_kw_handles_dual_slots_and_restrictions(self) -> None:
        sent: list[str] = []
        chest_look_count = 0

        async def fake_transport(cmd: str) -> list[str]:
            nonlocal chest_look_count
            sent.append(cmd)
            if cmd == "look in ches" or cmd == "look in chest":
                chest_look_count += 1
                if chest_look_count == 1:
                    return list(CHEST_1731_OUTPUT)
                return list(CHEST_1731_OUTPUT)  # renewable chest restocks with four of each item
            if cmd.startswith("get "):
                parts = cmd.split()
                item_kw = parts[1] if len(parts) > 1 else ""
                # Simulate first keyword ('hilorex') failing for "The Visor of Hilorex" -> second kw ('visor') succeeds
                if item_kw == "hilorex":
                    return ["You do not see that here."]
                if item_kw == "visor":
                    return ["You get The Visor of Hilorex from a chest of armor."]
                # Simulate first keyword failing for "a pair of soft leather boots" -> second kw succeeds
                if item_kw == "boots":
                    return ["You do not see that here."]
                return [f"You get {item_kw} from a chest of armor."]
            if cmd == "wear visor":
                return ["You cannot wear The Visor of Hilorex due to your class."]
            if cmd.startswith("wear "):
                return ["You wear it."]
            if cmd == "equipment":
                return [
                    "You are using:",
                    "<worn on body>      an iron breastplate",
                    "<worn around neck>  a necklace of protection",
                    "<worn around neck>  a medallion of defense",
                    "<worn around wrist> an iron bracer",
                    "<worn around wrist> a bracelet of defense",
                    "<worn on legs>      leather leggings",
                    "<worn on feet>      a pair of soft leather boots",
                ]
            return []

        gate = CommandGate(self.db, fake_transport)
        surv = SurvivalPlanner(self.db, gate)
        eq = EquipmentManager(self.db, gate, surv)

        async def run() -> dict:
            r1 = await eq.run_starter_chest_step(container_keyword="ches")
            r2 = await eq.run_starter_chest_step(container_keyword="ches")
            return {"r1": r1, "r2": r2}

        out = asyncio.run(run())
        r1 = out["r1"]
        r2 = out["r2"]
        self.assertTrue(r1["ok"])
        self.assertEqual(r1["listed_count"], 13)
        self.assertEqual(len(r1["items_taken"]), 13)
        self.assertTrue(r1["chest_processed"])
        self.assertEqual(r1["stock_count"], 52)
        self.assertEqual(len(r1["remaining_items"]), 13)
        self.assertEqual(r2["listed_count"], 13)
        self.assertTrue(self.db.get_kv("starter_chest_processed"))
        # Dual slots tracked separately
        self.assertIn("neck", r1["items_equipped"])
        self.assertIn("neck_2", r1["items_equipped"])
        self.assertIn("wrist", r1["items_equipped"])
        self.assertIn("wrist_2", r1["items_equipped"])
        persisted_slots = {row['slot'] for row in self.db.get_equipped_gear()}
        self.assertIn('neck', persisted_slots)
        self.assertIn('neck_2', persisted_slots)
        self.assertIn('legs', persisted_slots)
        self.assertIn('feet', persisted_slots)

        # Restriction recorded for Psionicist and skipped on second run
        restrictions = self.db.get_item_restrictions("Psionicist")
        self.assertEqual(len(restrictions), 1)
        self.assertEqual(restrictions[0]["item_name"], "the visor of hilorex")
        # Confirm second run did NOT retry "get visor ches" or "wear visor"
        r1_visor_wears = [c for c in sent if c == "wear visor"]
        self.assertEqual(len(r1_visor_wears), 1)
        r1_visor_gets = [c for c in sent if c == "get visor ches"]
        self.assertEqual(len(r1_visor_gets), 1)

        # Verify all 13 items saved in items table with source='newbie chest' even without identify
        rows = self.db.conn.execute(
            "SELECT name, source, times_seen FROM items WHERE source = 'newbie chest'"
        ).fetchall()
        self.assertEqual(len(rows), 13)
        # The test inspected the renewable stock twice; times_seen counts
        # observations, not physical copies in the chest or unique acquisitions.
        self.assertTrue(all(int(row["times_seen"]) == 2 for row in rows))

        # Verify CommandGate was not asked to send more than 3 keyword attempts per item (Visor took 2: hilorex -> visor)
        self.assertLessEqual(len(r1_visor_gets) + len(r1_visor_wears), 3)

    def test_starter_smithy_ignores_gurg_greeting_enforces_30s_cooldown_and_wields_weapon(self) -> None:
        clock_now = [100.0]
        sent: list[str] = []

        async def fake_transport(cmd: str) -> list[str]:
            sent.append(cmd)
            if cmd == "say I need a weapon":
                return [
                    "Gurg nods and forges a weapon for you.",
                    "Gurg gives you a finely tempered iron dagger.",
                ]
            if cmd == "inventory":
                return [
                    "You are carrying:",
                    "  a finely tempered iron dagger",
                ]
            if cmd == "wield dagger":
                return ["You wield a finely tempered iron dagger."]
            if cmd == "equipment":
                return ["You are using:", "<wielded> a finely tempered iron dagger"]
            return []

        gate = CommandGate(self.db, fake_transport, clock=lambda: clock_now[0])
        surv = SurvivalPlanner(self.db, gate, clock=lambda: clock_now[0])
        eq = EquipmentManager(self.db, gate, surv, clock=lambda: clock_now[0])

        greeting_lines = [
            "A huge Cyclopean blacksmith is here forging weapons and armor.",
            "Gurg looks up from his work momentarily as Moomo enters.",
            'Gurg tells you, "I make what can, so only take what need."',
        ]

        async def run() -> tuple[dict, dict, dict]:
            first = await eq.run_starter_smithy_step(
                incoming_lines=greeting_lines, clock=lambda: clock_now[0], cooldown_sec=30.0
            )
            clock_now[0] += 10.0  # within 30s cooldown
            second = await eq.run_starter_smithy_step(
                incoming_lines=greeting_lines, clock=lambda: clock_now[0], cooldown_sec=30.0
            )
            clock_now[0] += 25.0  # past 30s cooldown
            third = await eq.run_starter_smithy_step(
                incoming_lines=greeting_lines, clock=lambda: clock_now[0], cooldown_sec=30.0
            )
            return first, second, third

        first, second, third = asyncio.run(run())
        self.assertTrue(first["sent"])
        self.assertTrue(first["wielded"])
        self.assertEqual(first["weapon"], "a finely tempered iron dagger")
        self.assertFalse(second["sent"])
        self.assertEqual(second["reason"], "smithy_cooldown_active")
        self.assertTrue(third["sent"])
        self.assertEqual(sent.count("say I need a weapon"), 2)

        row = self.db.conn.execute(
            "SELECT * FROM items WHERE source = 'Gurg'"
        ).fetchone()
        self.assertIsNotNone(row)
        self.assertEqual(row["wear_location"], "wield")
        self.assertEqual(row["name"], "a finely tempered iron dagger")


    def test_starter_smithy_does_not_record_transport_ok_refusal_as_equipped(self) -> None:
        sent: list[str] = []

        async def fake_transport(cmd: str) -> list[str]:
            sent.append(cmd)
            if cmd == "say I need a weapon":
                return ["Gurg gives you a finely tempered iron dagger."]
            if cmd == "inventory":
                return ["You are carrying:", "  a finely tempered iron dagger"]
            if cmd.startswith("wield "):
                # CommandGate outcome is still "ok" because the MUD replied,
                # but this is a gameplay refusal, not a successful equip.
                return ["You cannot wield that."]
            if cmd == "equipment":
                return ["You are using:", "Nothing."]
            return []

        gate = CommandGate(self.db, fake_transport)
        surv = SurvivalPlanner(self.db, gate)
        eq = EquipmentManager(self.db, gate, surv)

        result = asyncio.run(eq.run_starter_smithy_step())

        self.assertTrue(result["sent"])
        self.assertFalse(result["wielded"])
        self.assertEqual(self.db.get_equipped_gear("wield"), [])
        self.assertIn("equipment", sent)

class TestLineClassificationAndUnknownDedup(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = str(Path(self._tmp.name) / "test.db")
        self.cfg = BotConfig(db_path=self.db_path)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_known_room_mob_tell_ambient_failure_lines_not_logged_unknown(self) -> None:
        brain = BotBrain(self.cfg)
        try:
            lines = [
                "A stray dog arrives from the north.",
                "A cloud giant floats in from the east.",
                "A town guard leaves south.",
                "Gurg looks up from his work momentarily as Moomo enters.",
                'Gurg tells you, "I make what can, so only take what need."',
                "The sound of a hammer against metal, comes from the northeast.",
                "The clash of steel can be heard in the distance.",
                "The chest of armor in the corner beckons you near it.",
                "You hear seagulls in the distance.",
                "You do not see that here.",
                "Gorstal stands here, ready to attack.",
            ]
            for l in lines:
                brain.on_incoming_line(l, l)

            cnt = brain.db.get_unknown_lines_distinct_count(unresolved_only=False)
            self.assertEqual(cnt, 0)
            # Gorstal is benign presence, never combat
            st = brain.db.get_character_state()
            self.assertFalse(bool(st.get("in_combat")))
            self.assertIsNone(brain.combat.active_fight)
        finally:
            brain.db.close()

    def test_unknown_lines_deduplicated_and_capped_at_5000(self) -> None:
        db = BotDatabase(self.db_path)
        try:
            # 5 repetitions with ANSI/case/whitespace variants -> 1 distinct pattern, seen_count == 5
            variants = [
                "Weird sigil glows briefly.",
                "\x1b[36mWeird sigil glows briefly.\x1b[0m",
                "  WEIRD   sigil glows briefly. ",
                "weird sigil\tglows briefly.",
                "\x1b[1;33mWeird Sigil Glows Briefly.\x1b[0m",
            ]
            for v in variants:
                db.log_unknown_line(v, v, "world")
            self.assertEqual(db.get_unknown_lines_distinct_count(), 1)
            row = db.conn.execute("SELECT seen_count FROM unknown_lines").fetchone()
            self.assertEqual(row["seen_count"], 5)

            # Insert 5060 distinct patterns (50 resolved, rest unresolved) -> capped at 5000, all 50 resolved evicted first
            for i in range(5060):
                row_id = db.log_unknown_line(f"Distinct pattern alpha-{i}", f"Distinct pattern alpha-{i}", "world")
                if i < 50:
                    db.conn.execute("UPDATE unknown_lines SET resolved = 1 WHERE id = ?", (row_id,))
            db.conn.commit()
            total = db.conn.execute("SELECT COUNT(*) AS c FROM unknown_lines").fetchone()["c"]
            self.assertLessEqual(total, 5000)
            resolved_rem = db.conn.execute("SELECT COUNT(*) AS c FROM unknown_lines WHERE resolved = 1").fetchone()["c"]
            self.assertEqual(resolved_rem, 0)
        finally:
            db.close()

    def test_paused_stuck_panel_payload_and_lua_renderer(self) -> None:
        brain = BotBrain(self.cfg)
        try:
            # Dedup unknown lines -> distinct count reported
            for v in (
                "Strange mist swirls.",
                "\x1b[35mStrange mist swirls.\x1b[0m",
                "  strange  MIST   swirls. ",
                "STRANGE mist swirls.",
            ):
                brain.db.log_unknown_line(v, v, "world")
            brain.orchestrator.paused_stuck = True
            brain.orchestrator.current_task = "PAUSED_STUCK"
            brain.orchestrator.current_reason = "Paused after 5-minute stuck recovery (look, recall, map re-sync)."
            payload = brain.orchestrator.build_status_payload()
            self.assertEqual(payload["state"], "PAUSED_STUCK")
            self.assertEqual(payload["unknown_lines_count"], 1)
            self.assertIn("stuck recovery", payload["reason"])
            self.assertIn("PAUSED", payload["banner"])

            lua_text = Path("mudlet/dod_bot_bridge.lua").read_text(encoding="utf-8")
            self.assertIn('s.state == "PAUSED_STUCK"', lua_text)
            self.assertIn("PAUSED_STUCK:", lua_text)
        finally:
            brain.db.close()


if __name__ == "__main__":
    unittest.main()
