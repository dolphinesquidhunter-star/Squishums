"""Regression tests for the 5 post-implementation defect verification areas."""

from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path

from dod_bot_pkg.brain import BotBrain
from dod_bot_pkg.bosses import BossEngine
from dod_bot_pkg.combat import CombatEngine
from dod_bot_pkg.command_gate import CommandGate, FailedActionError
from dod_bot_pkg.config import BotConfig
from dod_bot_pkg.db import BotDatabase
from dod_bot_pkg.egg_importer import import_egg_knowledge, parse_egg_file
from dod_bot_pkg.equipment import EquipmentManager
from dod_bot_pkg.hunting import HuntingManager
from dod_bot_pkg.knowledge import KnowledgeManager
from dod_bot_pkg.learning import LearningEngine
from dod_bot_pkg.mapper import WorldMapper, parse_look_block
from dod_bot_pkg.mudlet_map import MudletMapBuilder
from dod_bot_pkg.parser import StreamParser
from dod_bot_pkg.planner import TaskPlanner
from dod_bot_pkg.quest_catalog import QuestCatalogManager
from dod_bot_pkg.quests import QuestManager
from dod_bot_pkg.skills import SkillsManager
from dod_bot_pkg.survival import SurvivalPlanner
from dod_bot_pkg.world_intelligence import WorldIntelligenceEngine


class FakeClock:
    def __init__(self, now: float = 5000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, sec: float) -> float:
        self.now += sec
        return self.now


class TestArea1QuestPriority(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db = BotDatabase(Path(self._tmp.name) / "area1.db")
        self.clock = FakeClock()

    def tearDown(self) -> None:
        self.db.close()
        self._tmp.cleanup()

    def _build_planner(self) -> tuple[TaskPlanner, QuestManager, QuestCatalogManager]:
        gate = CommandGate(self.db, lambda _c: asyncio.sleep(0, result=[]), clock=self.clock)
        surv = SurvivalPlanner(self.db, gate, clock=self.clock)
        combat = CombatEngine(self.db, gate, surv, clock=self.clock)
        skills = SkillsManager(self.db, gate, surv)
        equip = EquipmentManager(self.db, gate, surv)
        learning = LearningEngine(self.db, clock=self.clock)
        mapper = WorldMapper(self.db, gate, mirror_to_mudlet=False, clock=self.clock)
        cat_mgr = QuestCatalogManager(self.db)
        bosses = BossEngine(self.db, gate, surv, skills=skills, clock=self.clock)
        hunting = HuntingManager(self.db, gate, bosses=bosses, combat=combat, skills=skills)
        qm = QuestManager(
            self.db,
            gate,
            surv,
            learning=learning,
            catalogue=cat_mgr,
            combat=combat,
            skills=skills,
            bosses=bosses,
        )
        planner = TaskPlanner(
            self.db,
            surv,
            combat,
            skills,
            equip,
            quests=qm,
            learning=learning,
            mapper=mapper,
            bosses=bosses,
            hunting=hunting,
            quest_priority_min_level=80,
        )
        return planner, qm, cat_mgr

    def test_level5_hobgoblin_hunting_not_hijacked_by_catalog_yigos_quest(self) -> None:
        r_town = self.db.upsert_room(1716, "Training Room", "Hobgoblin Keep", visited=True)
        self.db.upsert_area("Hobgoblin Keep", "{ 1 10} Hobgoblin Keep", level_range="1-10", rec_min_level=1, rec_max_level=10)
        self.db.update_character_vitals(
            char_name="Squishums",
            class_name="Warrior",
            level=5,
            hp_cur=110,
            hp_max=110,
            resource_type="mana",
            resource_cur=80,
            resource_max=80,
            mv_cur=120,
            mv_max=120,
            practice_points=0,
            room_vnum=1716,
            room_title="Training Room",
            room_area="Hobgoblin Keep",
            room_key=r_town,
        )
        self.db.set_kv("active_hunt_target", "hobgoblin")
        self.db.set_kv("active_hunt_area", "Hobgoblin Keep")
        self.db.upsert_mob("hobgoblin", mob_level=4)
        self.db.record_mob_spawn("hobgoblin", r_town, 1716, "Hobgoblin Keep")

        planner, qm, cat_mgr = self._build_planner()
        cat_mgr.ingest_help_entry(
            "KILL YIGOS",
            (
                "Kill Yigos\n"
                "The notorious hobgoblin commander, Yigos, resides in Hobgoblin Keep.\n\n"
                "Suggested Level : 8\n"
                "Difficulty      : Easy\n"
                "Quest Points    : Poor\n"
                "Mobiles         : Easy\n"
                "Puzzle          : None\n"
                "Equipment       : Poor\n"
            ),
        )
        # Also record an optional clerk quest matching hobgoblin/Yigos
        self.db.upsert_quest_record(
            "Kill Yigos",
            "Kill Yigos",
            source_type="clerk",
            status="pending",
            target_mob="Yigos",
            target_area="Hobgoblin Keep",
            rewards_text="quest points",
        )

        # Catalog/clerk Yigos quest is NOT a genuine starter exception
        self.assertFalse(qm.is_starter_quest({"quest_name": "Kill Yigos", "source_type": "clerk"}))
        self.assertFalse(qm.is_starter_quest({"quest_name": "KILL YIGOS", "source_type": "catalog"}))

        # Hunting ordinary hobgoblin must NOT activate reward_goal or switch to quest
        rg = planner._quest_reward_goal_matches(self.db.get_character_state())
        self.assertFalse(rg["active"])

        task = planner.plan_next_task(self.db.get_character_state())
        self.assertNotEqual(task.task_type, "quest")
        self.assertEqual(task.category, "hunting")

    def test_genuine_starter_yigos_does_not_force_direct_quest_below_min_level(self) -> None:
        r_town = self.db.upsert_room(1716, "Training Room", "Hobgoblin Keep", visited=True)
        self.db.upsert_area("Hobgoblin Keep", "{ 1 10} Hobgoblin Keep", level_range="1-10", rec_min_level=1, rec_max_level=10)
        self.db.update_character_vitals(
            char_name="Squishums",
            class_name="Warrior",
            level=5,
            hp_cur=110,
            hp_max=110,
            resource_type="mana",
            resource_cur=80,
            resource_max=80,
            mv_cur=120,
            mv_max=120,
            practice_points=0,
            room_vnum=1716,
            room_title="Training Room",
            room_area="Hobgoblin Keep",
            room_key=r_town,
        )
        self.db.set_kv("active_hunt_target", "orc thief")
        self.db.set_kv("active_hunt_area", "Hobgoblin Keep")
        self.db.upsert_quest_record(
            "Slay Yigos",
            "Slay Yigos",
            source_type="starter",
            status="active",
            target_mob="Yigos",
            target_area="Hobgoblin Keep",
        )

        planner, qm, _cat_mgr = self._build_planner()
        self.assertTrue(qm.is_starter_quest({"quest_name": "Slay Yigos", "source_type": "starter"}))

        # Keep rooms exist, so orc_thief ladder step is chosen instead of premature Yigos quest
        task = planner.plan_next_task(self.db.get_character_state())
        self.assertNotEqual(task.task_type, "quest")

        # Even if Keep rooms were absent / orc thief unmapped, below Lv 80 must NOT fall back to quest="Slay Yigos"
        self.db.conn.execute("DELETE FROM rooms")
        self.db.conn.commit()
        r_plain = self.db.upsert_room(3001, "Market Square", "Midgaard", visited=True)
        self.db.update_character_vitals(
            room_vnum=3001,
            room_title="Market Square",
            room_area="Midgaard",
            room_key=r_plain,
        )
        task_no_keep = planner.plan_next_task(self.db.get_character_state())
        self.assertNotEqual(task_no_keep.task_type, "quest")


class TestArea2MapDataIntegrity(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db = BotDatabase(Path(self._tmp.name) / "area2.db")

    def tearDown(self) -> None:
        self.db.close()
        self._tmp.cleanup()

    def test_interleaved_inventory_and_exits_never_become_room_title(self) -> None:
        block = [
            "You are carrying(3/5):",
            "  a canteen",
            "  a practice sword",
            "  some rations",
            "[Exits: north south]",
            "Training Room",
            "Weapons and wooden dummies line the walls of this chamber.",
            "[Exits: north south]",
        ]
        parsed = parse_look_block(block, fallback_area="Hobgoblin Keep")
        self.assertEqual(parsed.title, "Training Room")
        self.assertEqual([e.direction for e in parsed.exits], ["north", "south"])
        self.assertNotIn("carrying", parsed.title.lower())
        self.assertFalse(parsed.title.startswith("[Exits"))

    def test_phantom_1715_1716_titles_purged_and_rejected_by_mudlet_builder(self) -> None:
        self.db.upsert_area("Hobgoblin Keep", "{ 1 10} Hobgoblin Keep", level_range="1-10", rec_min_level=1, rec_max_level=10)
        rk_bad_1715 = self.db.upsert_room(1715, "Kid nods solemnly.", "Hobgoblin Keep", visited=True)
        rk_bad_1716_inv = self.db.upsert_room(1716, "You are carrying(3/5):", "Hobgoblin Keep", visited=True)
        rk_bad_1716_spell = self.db.upsert_room(
            1716, "The Avatar of Hilorex utters the word 'piyart'.", "Hobgoblin Keep", visited=True
        )
        rk_real_1716 = self.db.upsert_room(1716, "Training Room", "Hobgoblin Keep", visited=True)
        rk_real_1716_alt = self.db.upsert_room(1716, "Hidden Tunnel", "Hobgoblin Keep", visited=True)

        # Pre-seed polluted Mudlet mirror cache as occurred in earlier logs
        self.db.set_kv(
            "mudlet_mirrored_titles",
            {
                "1715": "Kid nods solemnly.",
                "1716": "You are carrying(3/5):",
            },
        )

        # Builder purges invalid titles from mirrored cache and skips them in ops
        builder = MudletMapBuilder(self.db)
        mirrored = self.db.get_kv("mudlet_mirrored_titles") or {}
        self.assertNotIn("1715", mirrored)
        self.assertNotIn("1716", mirrored)

        built = builder.build_operations(current_vnum=1716)
        emitted_titles = {
            op.get("title") or op.get("new_title")
            for op in built.ops
            if op["op"] in ("add_room", "update_room", "flag_title_change")
        }
        self.assertNotIn("Kid nods solemnly.", emitted_titles)
        self.assertNotIn("You are carrying(3/5):", emitted_titles)
        self.assertNotIn("The Avatar of Hilorex utters the word 'piyart'.", emitted_titles)
        self.assertIn("Training Room", emitted_titles)

        # Mapper phantom sanitization removes polluted DB rows while keeping genuine rooms
        gate = CommandGate(self.db, lambda _c: asyncio.sleep(0, result=[]))
        mapper = WorldMapper(self.db, gate, mirror_to_mudlet=False)
        res = mapper.sanitize_phantom_rooms()
        self.assertGreaterEqual(res["phantom_rooms_removed"], 3)
        self.assertIsNone(self.db.get_room(rk_bad_1715))
        self.assertIsNone(self.db.get_room(rk_bad_1716_inv))
        self.assertIsNone(self.db.get_room(rk_bad_1716_spell))
        self.assertIsNotNone(self.db.get_room(rk_real_1716))
        self.assertIsNotNone(self.db.get_room(rk_real_1716_alt))


class TestArea3HelpKnowledgeUsability(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db = BotDatabase(Path(self._tmp.name) / "area3.db")

    def tearDown(self) -> None:
        self.db.close()
        self._tmp.cleanup()

    def test_egg_import_dedup_provenance_and_unified_retrieval(self) -> None:
        egg_path = Path(__file__).resolve().parent.parent / "knowledge" / "sources" / "egg.txt"
        self.assertTrue(egg_path.exists(), "knowledge/sources/egg.txt must exist")
        km = KnowledgeManager(self.db)
        wi = WorldIntelligenceEngine(self.db)

        first = import_egg_knowledge(km, egg_path=egg_path, run_indexers=True, world_intel=wi)
        self.assertGreaterEqual(first["help_captured"], 814)
        parsed_egg = parse_egg_file(egg_path.read_text(encoding="utf-8", errors="replace"))
        expected_topic_keys = {
            str(entry.get("primary_keyword") or "").strip().upper()
            for source_entries in (parsed_egg["hlist_entries"], parsed_egg["help_entries"])
            for entry in source_entries
            if str(entry.get("primary_keyword") or "").strip()
        }
        self.assertEqual(first["hlist_entries"], first["hlist_declared_total"])
        self.assertEqual(first["help_entries_parsed"], len(parsed_egg["help_entries"]))
        self.assertEqual(
            first["help_captured"] + first["help_refused"] + first["help_immortal_only"],
            first["help_entries_parsed"],
        )
        topic_count_1 = self.db.conn.execute("SELECT COUNT(*) FROM help_topics").fetchone()[0]
        self.assertEqual(topic_count_1, len(expected_topic_keys), msg=f"Egg import summary: {first!r}")

        dup_count = self.db.conn.execute(
            "SELECT COUNT(*) FROM (SELECT UPPER(primary_keyword) AS u FROM help_topics GROUP BY u HAVING COUNT(*) > 1)"
        ).fetchone()[0]
        self.assertEqual(dup_count, 0)

        # Idempotent re-import produces no duplicates
        import_egg_knowledge(km, egg_path=egg_path, run_indexers=True, world_intel=wi)
        topic_count_2 = self.db.conn.execute("SELECT COUNT(*) FROM help_topics").fetchone()[0]
        self.assertEqual(topic_count_2, topic_count_1)

        for topic in ("create food", "alignment", "start", "quests", "dualclass", "bite"):
            body = self.db.get_help_topic_body(topic)
            self.assertTrue(bool(body), f"Expected help_topics body for '{topic}'")
            guidance = km.query_unified_guidance(topic, world_intel=wi)
            self.assertGreaterEqual(
                int(guidance.get("provenance_rank") or 0),
                2,
                f"Expected unified guidance provenance >= documented for '{topic}': {guidance}",
            )
            self.assertTrue(
                bool(guidance.get("established_claims") or guidance.get("world_entities")),
                f"Expected claims or world entities for '{topic}': {guidance}",
            )
            self.assertIn(
                guidance.get("provenance_tier"),
                ("documented", "live_observation", "verified_mechanic", "empirical_corroborated", "player"),
            )


class TestArea4SurvivalAndResourceDecisions(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db = BotDatabase(Path(self._tmp.name) / "area4.db")
        self.clock = FakeClock()

    def tearDown(self) -> None:
        self.db.close()
        self._tmp.cleanup()

    def test_help_prose_does_not_false_trigger_hunger_or_thirst(self) -> None:
        parser = StreamParser()
        prose_lines = [
            "When you are hungry or thirsty, you will be notified automatically.",
            "SCORE will also tell you if you are starving or dying of thirst.",
            "You can see if you are hungry and thirsty in SCORE.",
        ]
        for line in prose_lines:
            evts = parser.feed_line(line)
            self.assertTrue(
                all(e.kind not in ("hunger", "thirst") for e in evts),
                f"Help prose falsely parsed as {[e.kind for e in evts]}: {line}",
            )

        real_peckish = parser.feed_line("You are a mite peckish.")[-1]
        self.assertEqual(real_peckish.kind, "hunger")
        self.assertEqual(real_peckish.data["severity"], 1)

        real_hunger = parser.feed_line("You are hungry.")[-1]
        self.assertEqual(real_hunger.kind, "hunger")
        self.assertEqual(real_hunger.data["severity"], 2)

        real_starving = parser.feed_line("You are STARVING!")[-1]
        self.assertEqual(real_starving.kind, "hunger")
        self.assertEqual(real_starving.data["severity"], 3)

        real_thirst = parser.feed_line("You are DYING of THIRST!")[-1]
        self.assertEqual(real_thirst.kind, "thirst")
        self.assertEqual(real_thirst.data["severity"], 3)

    def test_create_food_skips_low_mana_and_avoids_repeat_spam(self) -> None:
        sent: list[str] = []
        mana_failure_mode = False

        async def transport(cmd: str) -> list[str]:
            sent.append(cmd)
            if mana_failure_mode and cmd.startswith("cast"):
                return ["You don't have enough mana."]
            if cmd.startswith("cast"):
                return ["A mushroom suddenly appears."]
            if cmd == "look":
                return ["Training Room", "[Exits: north south]"]
            return ["I see no mushroom here."]

        gate = CommandGate(self.db, transport, clock=self.clock)
        surv = SurvivalPlanner(self.db, gate, clock=self.clock)
        self.db.upsert_character_skill(
            char_name="Squishums",
            class_name="Warrior",
            skill_type="spell",
            skill_name="create food",
            unlocked_level=1,
            current_pct=75,
            adept_pct=75,
            category="magical",
            practice_verified=True,
        )
        self.db.update_character_vitals(
            char_name="Squishums",
            class_name="Warrior",
            level=5,
            hp_cur=100,
            hp_max=100,
            resource_type="mana",
            resource_cur=0,
            resource_max=100,
            mv_cur=100,
            mv_max=100,
        )

        # At 0 mana -> skip create food completely
        res_zero = asyncio.run(surv.satisfy_hunger(inventory_lines=[], room_lines=[]))
        self.assertFalse(res_zero.satisfied)
        self.assertEqual(sent, [])

        # At 50 mana -> casts once
        self.db.update_character_vitals(resource_cur=50)
        res_ok = asyncio.run(surv.satisfy_hunger(inventory_lines=[], room_lines=[]))
        cast_cmds_1 = [c for c in sent if c == "cast 'create food'"]
        self.assertEqual(cast_cmds_1, ["cast 'create food'"])
        self.assertFalse(res_ok.satisfied)

        # Subsequent tick within 30s cooldown -> must NOT spam create food again
        self.clock.advance(5.0)
        asyncio.run(surv.satisfy_hunger(inventory_lines=[], room_lines=[]))
        cast_cmds_2 = [c for c in sent if c == "cast 'create food'"]
        self.assertEqual(len(cast_cmds_2), 1)

        # After cooldown elapses, explicit insufficient mana response backs off via gate
        self.clock.advance(31.0)
        mana_failure_mode = True
        asyncio.run(surv.satisfy_hunger(inventory_lines=[], room_lines=[]))
        cast_cmds_3 = [c for c in sent if c == "cast 'create food'"]
        self.assertEqual(len(cast_cmds_3), 2)
        self.assertTrue(gate.is_on_cooldown("survival:create_food"))

    def test_blocked_exit_marked_without_blind_retry(self) -> None:
        r_start = self.db.upsert_room(1716, "Training Room", "Hobgoblin Keep", visited=True)
        self.db.upsert_room_exit(r_start, "east", verified=False)
        self.db.update_character_vitals(
            room_vnum=1716,
            room_title="Training Room",
            room_area="Hobgoblin Keep",
            room_key=r_start,
            position="standing",
        )
        sent: list[str] = []

        async def transport(cmd: str) -> list[str]:
            sent.append(cmd)
            return ["Alas, you cannot go that way."]

        gate = CommandGate(self.db, transport, clock=self.clock)
        mapper = WorldMapper(self.db, gate, mirror_to_mudlet=False, clock=self.clock)
        mapper.current_room_key = r_start

        ok, room_after = asyncio.run(mapper.step_move("east"))
        self.assertFalse(ok)
        self.assertEqual(room_after, r_start)
        self.assertEqual(sent, ["east"])
        ex = self.db.get_room_exit(r_start, "east")
        self.assertIsNotNone(ex)
        self.assertEqual(ex["failure_category"], "permanent_blocked")
        self.assertIsNotNone(ex["blocked_reason"])


class TestArea5StopAndDeathSafety(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.clock = FakeClock()
        self.cfg = BotConfig(
            db_path=str(Path(self._tmp.name) / "area5.db"),
            profiles_path=str(Path(self._tmp.name) / "missing_profiles.json"),
            non_combat_min_delay=0.0,
            non_combat_max_delay=0.0,
        )
        self.brain = BotBrain(self.cfg, clock=self.clock)

    def tearDown(self) -> None:
        self.brain.db.close()
        self._tmp.cleanup()

    def test_botstop_purges_queued_http_commands_and_blocks_gate(self) -> None:
        self.brain._http_session_active = True
        self.brain._http_outbound_queue.extend(
            [
                {"cmd": "kill orc"},
                {"cmd": "", "allow_empty": True},
                {"type": "status", "status": "running"},
            ]
        )
        self.brain._http_outbound_event.set()
        self.brain.kill_switch_active = False

        self.brain.engage_botstop("#botstop")
        self.assertTrue(self.brain.kill_switch_active)
        self.assertTrue(self.brain.orchestrator.kill_switch_active)
        # No command packets remain queued; status packet preserved
        self.assertEqual(len(self.brain._http_outbound_queue), 1)
        self.assertEqual(self.brain._http_outbound_queue[0]["type"], "status")

        # Even if a stray cmd packet is injected later while kill_switch_active=True, drain strips it
        self.brain._http_outbound_queue.append({"cmd": "east"})
        drained = self.brain._drain_http_outbound()
        self.assertFalse(any("cmd" in p or p.get("type") == "cmd" for p in drained))

        with self.assertRaises(FailedActionError):
            asyncio.run(self.brain.gate.send("look"))

    def test_player_killed_halts_bot_starts_corpse_timer_and_flags_room(self) -> None:
        rk = self.brain.db.upsert_room(1734, "Yigos's Chamber", "Hobgoblin Keep", visited=True)
        self.brain.db.update_character_vitals(
            char_name="Squishums",
            room_vnum=1734,
            room_title="Yigos's Chamber",
            room_area="Hobgoblin Keep",
            room_key=rk,
            hp_cur=12,
            hp_max=110,
        )
        self.brain._http_outbound_queue.append({"cmd": "kick"})
        self.brain.on_incoming_line("You have been KILLED!!", "You have been KILLED!!")

        self.assertTrue(self.brain.kill_switch_active)
        self.assertTrue(self.brain.orchestrator.kill_switch_active)
        self.assertEqual(self.brain.panel_alert, "PLAYER KILLED: bot stopped")
        self.assertEqual(self.brain._http_outbound_queue, [])

        rem = self.brain.survival.corpse_time_remaining()
        self.assertIsNotNone(rem)
        self.assertGreater(rem, 800.0)
        room = self.brain.db.get_room(rk)
        self.assertEqual(room["dangerous"], 1)

        with self.assertRaises(FailedActionError):
            asyncio.run(self.brain.gate.send("recall"))


if __name__ == "__main__":
    unittest.main()
