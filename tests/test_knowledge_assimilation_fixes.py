"""Verification tests for Sprint 1-5 knowledge assimilation & audit gap closures:
- Cartobot (3) precedence & fallback status reporting
- BotBrain.assimilate_repository_knowledge() preloading all 13 DoD slist classes, egg.txt, and Cartobot deltas
- Permanent light protection (Eye of Hilorex never displaced by burnable torch)
- HELP TRAIN disabled pre-gate preventing wasted trainer trips
- Boss HIT_MARGIN (2.5x one-round lethal burst) danger & readiness gate
- Favor hysteresis (tolerated -> liked) & TaskPlanner prefer_easy kill+sac routing
- Alignment drift soft/max (150/220) safety guards including unknown-alignment block
- Post-flee step-away before recall scroll recite & strict in-combat recall scroll block
- End-to-end offline progression checkpoints (Lv 1 -> 10 -> 25 -> 50 -> 75 -> 80 -> 90 -> 100 -> dualclass)
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

import dod_bot_pkg.cartobot_importer as cb_imp
from dod_bot_pkg.egg_importer import import_egg_knowledge, parse_egg_file
from dod_bot_pkg.bosses import HIT_MARGIN
from dod_bot_pkg.brain import BotBrain
from dod_bot_pkg.config import BotConfig
from dod_bot_pkg.skills import SkillsManager


class FakeMonoClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.t = float(start)

    def __call__(self) -> float:
        return self.t

    def advance(self, sec: float) -> float:
        self.t += float(sec)
        return self.t


class FakeWallClock:
    def __init__(self, start: float = 1_760_000_000.0) -> None:
        self.t = float(start)

    def __call__(self) -> float:
        return self.t

    def advance(self, sec: float) -> float:
        self.t += float(sec)
        return self.t


class KnowledgeAssimilationFixesTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = str(Path(self.tmp.name) / "test_assimilation.db")
        self.mono = FakeMonoClock()
        self.wall = FakeWallClock()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_01_cartobot_3_precedence_and_exact_source_identity(self) -> None:
        status = cb_imp.cartobot_3_source_status()
        self.assertTrue(status["cartobot_3_present"])
        self.assertEqual(status["cartobot_3_status"], "present")
        source = Path(status["cartobot_3_path"])
        self.assertEqual(source.name, "cartobot-src (3).zip")
        self.assertEqual(
            hashlib.sha256(source.read_bytes()).hexdigest(),
            "23fa681d32e48fb683243a11c573c7abf35ce71676510c53c0703381f0c93fee",
        )
        sections = cb_imp.parse_cartobot_zip_bytes(source.read_bytes())
        self.assertIn("cartobot/dodbot.py", sections)
        self.assertIn("cartobot/README.md", sections)
        self.assertGreater(sections["cartobot/dodbot.py"]["line_count"], 8000)

        with tempfile.TemporaryDirectory() as ztmp:
            root = Path(ztmp)
            (root / "dod_bot_pkg").mkdir(parents=True, exist_ok=True)
            fake_mod = root / "dod_bot_pkg" / "cartobot_importer.py"
            fake_mod.write_text("# stub\n", encoding="utf-8")
            zip3 = root / "cartobot-src (3).zip"
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w") as zf:
                zf.writestr("dodbot.py", "FOOD_SPEND = 12\n")
                zf.writestr("README.md", "**Test Patch (2026-12-26).** Added test rule.\n")
            zip3.write_bytes(buf.getvalue())

            with patch.object(cb_imp, "__file__", str(fake_mod)):
                resolved = cb_imp.resolve_cartobot_bundle_path()
                c3_stat = cb_imp.cartobot_3_source_status()
            self.assertEqual(resolved.resolve(), zip3.resolve())
            self.assertTrue(c3_stat["cartobot_3_present"])
            self.assertEqual(c3_stat["cartobot_3_status"], "present")

    def test_02_assimilate_repository_knowledge_preloads_all_slist_classes_and_ledger(self) -> None:
        cfg = BotConfig(db_path=self.db_path)
        brain = BotBrain(config=cfg, clock=self.mono, wall_clock=self.wall)
        try:
            slist_path = Path(__file__).resolve().parent.parent / "2026-12-20#23-05-18.txt"
            slist_hash = hashlib.sha256(slist_path.read_bytes()).hexdigest()
            # Simulate the legacy partial ledger produced before the 13-class hard gate.
            brain.db.set_kv(
                "slist_capture_import_ledger",
                {"file_hash": slist_hash, "classes": {"Mage": 12, "Cleric": 8}, "total_entries": 20},
            )
            egg_path = Path(__file__).resolve().parent.parent / "egg.txt"
            egg_hash = hashlib.sha256(egg_path.read_bytes()).hexdigest()
            # Simulate a same-hash legacy egg ledger without source-coverage proof.
            brain.db.set_kv(
                "egg_import_ledger",
                {"importer_version": "egg_importer_v1.0", "file_hash": egg_hash, "help_entries_parsed": 816},
            )
            summary1 = brain.assimilate_repository_knowledge()
            slist1 = summary1.get("slist") or {}
            self.assertTrue(slist1.get("imported"))
            self.assertTrue(slist1.get("complete"))
            expected_classes = {
                "mage", "cleric", "thief", "warrior", "vampire", "druid", "ranger",
                "augurer", "paladin", "assassin", "demon", "angel", "psionicist",
            }
            imported_classes = slist1.get("classes") or {}
            self.assertEqual({name.lower() for name in imported_classes}, expected_classes)
            self.assertTrue(all(int(count) > 0 for count in imported_classes.values()))
            self.assertGreater(int(slist1.get("total_entries") or 0), 0)
            self.assertIn("psioncist", [str(x).lower() for x in slist1.get("skipped_typos") or []])
            egg1 = summary1.get("egg") or {}
            self.assertTrue(egg1.get("complete"))
            self.assertEqual(egg1.get("hlist_declared_total"), 822)
            self.assertEqual(egg1.get("hlist_entries_parsed"), 822)
            self.assertEqual(egg1.get("sweeper_declared_total"), 822)
            self.assertEqual(egg1.get("sweeper_requests_parsed"), 822)
            self.assertEqual(egg1.get("help_entries_parsed"), 816)
            self.assertEqual(
                set(egg1.get("duplicate_topics") or []),
                {"HELP", "IMCLIST", "RCHANNELS", "RQUERY", "RWHO", "SAVE"},
            )
            self.assertEqual(egg1.get("duplicate_conflicts"), [])
            self.assertEqual(
                int(egg1.get("help_captured") or 0)
                + int(egg1.get("help_refused") or 0)
                + int(egg1.get("help_immortal_only") or 0),
                816,
            )
            parsed_egg = parse_egg_file(egg_path.read_text(encoding="utf-8", errors="replace"))
            expected_help_topics = {
                str(ent["primary_keyword"]).strip().upper()
                for ent in parsed_egg["help_entries"]
            }
            stored_help_topics = {
                str(row["primary_keyword"]).strip().upper()
                for row in brain.db.conn.execute("SELECT primary_keyword FROM help_topics").fetchall()
            }
            self.assertEqual(len(expected_help_topics), 816)
            self.assertTrue(expected_help_topics.issubset(stored_help_topics))
            self.assertTrue((brain.db.get_kv("egg_import_ledger") or {}).get("complete"))
            slist_ledger = brain.db.get_kv("slist_capture_import_ledger") or {}
            self.assertTrue(slist_ledger.get("complete"))
            self.assertEqual({name.lower() for name in slist_ledger.get("classes") or {}}, expected_classes)

            rows = brain.db.conn.execute(
                "SELECT DISTINCT class FROM skills"
            ).fetchall()
            cls_set = {str(r["class"]).strip().lower() for r in rows}
            self.assertTrue(expected_classes.issubset(cls_set))

            cb_ledger = brain.db.get_kv("cartobot_bundle_import_ledger") or {}
            self.assertTrue(cb_ledger.get("cartobot_3_present"))
            self.assertEqual(cb_ledger.get("cartobot_3_status"), "present")
            self.assertEqual(cb_ledger.get("bundle_name"), "cartobot-src (3).zip")
            self.assertEqual(
                cb_ledger.get("bundle_hash"),
                "23fa681d32e48fb683243a11c573c7abf35ce71676510c53c0703381f0c93fee",
            )
            self.assertTrue(bool(cb_ledger.get("effective_source_hash")))

            # Idempotent second call
            summary2 = brain.assimilate_repository_knowledge()
            self.assertFalse((summary2.get("slist") or {}).get("imported"))
            self.assertEqual((summary2.get("slist") or {}).get("reason"), "already_up_to_date")
            self.assertEqual((summary2.get("egg") or {}).get("reason"), "already_up_to_date")
        finally:
            brain.db.close()

    def test_egg_import_refuses_incomplete_help_sweeper_without_writes(self) -> None:
        cfg = BotConfig(db_path=str(Path(self.tmp.name) / "partial_egg.db"))
        brain = BotBrain(config=cfg, clock=self.mono, wall_clock=self.wall)
        try:
            source = Path(__file__).resolve().parent.parent / "egg.txt"
            partial_path = Path(self.tmp.name) / "partial-egg.txt"
            raw = source.read_text(encoding="utf-8", errors="replace")
            baseline_counts = {
                table: int(brain.db.conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
                for table in ("help_topics", "hlist_manifest", "knowledge_claims")
            }
            self.assertIn("ALL 822 HELP FILES COMPLETED", raw)
            partial_path.write_text(
                raw.replace("ALL 822 HELP FILES COMPLETED", "ALL 821 HELP FILES COMPLETED"),
                encoding="utf-8",
            )
            result = import_egg_knowledge(
                brain.knowledge,
                egg_path=partial_path,
                run_indexers=False,
            )
            self.assertFalse(result["imported"])
            self.assertFalse(result["complete"])
            self.assertEqual(result["reason"], "incomplete_egg_capture")
            self.assertEqual(result["sweeper_declared_total"], 821)
            self.assertEqual(result["sweeper_requests_parsed"], 822)
            for table, baseline in baseline_counts.items():
                self.assertEqual(
                    int(brain.db.conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]),
                    baseline,
                )
        finally:
            brain.db.close()

    def test_03_permanent_light_protected_against_burnable_torch(self) -> None:
        cfg = BotConfig(db_path=self.db_path)
        brain = BotBrain(config=cfg, clock=self.mono, wall_clock=self.wall)
        try:
            sent_cmds: list[str] = []

            async def _tp(cmd: str) -> list[str]:
                sent_cmds.append(cmd)
                return ["Ok."]

            brain.kill_switch_active = False
            brain.gate._transport_send = _tp
            brain.db.update_character_vitals(char_name="Squishums", level=10, class_name="Warrior")
            brain.db.upsert_equipped_gear(
                slot="light",
                item_key="itm_hilorex_eye",
                item_name="Eye of Hilorex",
                keyword="eye",
                score=10.0,
            )

            res = asyncio.run(
                brain.survival.ensure_light_equipped(
                    room_lines=["It is pitch black..."],
                    inventory_lines=["a wooden torch"],
                )
            )
            self.assertTrue(res["has_light"])
            self.assertEqual(res["action"], "permanent_light_protected")
            self.assertEqual(res["protected_item"], "Eye of Hilorex")
            self.assertEqual(sent_cmds, [])

            torch_item = {
                "item_key": "itm_torch",
                "name": "a wooden torch",
                "keyword": "torch",
                "wear_location": "light",
                "item_type": "light",
                "identified": 1,
                "raw_identify_text": "Object 'torch' is type light. Hit roll by 20.",
                "min_level": 1,
                "flags": "",
                "armor": 0,
                "hitroll": 20,
                "damroll": 20,
                "score": 99.0,
            }
            eq_res = asyncio.run(brain.equipment.equip_if_upgrade("torch", torch_item, target_slot="light"))
            self.assertFalse(eq_res["equipped"])
            self.assertEqual(eq_res["reason"], "permanent_light_protected")
            cur_light = next(
                (g for g in brain.db.get_equipped_gear() if g["slot"].lower() == "light"),
                None,
            )
            self.assertIsNotNone(cur_light)
            self.assertEqual(cur_light["item_name"], "Eye of Hilorex")
        finally:
            brain.db.close()

    def test_04_help_train_disabled_pre_gate_blocks_stat_training_trips(self) -> None:
        cfg = BotConfig(db_path=self.db_path)
        brain = BotBrain(config=cfg, clock=self.mono, wall_clock=self.wall)
        try:
            train_body = (
                "Syntax: train <attribute>\n"
                "The train command is no longer functional.\n"
                "You must keep your assigned attributes from character creation.\n"
            )
            brain.db.upsert_help_topic(
                "TRAIN",
                1,
                ["TRAIN"],
                "TRAIN",
                body_raw_ansi=train_body,
                body_plain=train_body,
            )
            parsed = brain.skills.parse_help_train(brain.db.get_help_topic_body("TRAIN"))
            self.assertTrue(parsed["disabled"])

            brain.db.update_character_vitals(
                char_name="Squishums",
                class_name="Warrior",
                level=5,
                practice_points=10,
                train_points=3,
            )
            backed_off = brain.skills.is_stat_training_backed_off()
            self.assertTrue(backed_off)
            self.assertTrue(bool(brain.db.get_kv("stat_training_disabled")))

            task = brain.planner.plan_next_task(brain.db.get_character_state())
            self.assertNotEqual(task.task_type, "train")
            self.assertNotEqual((task.metadata or {}).get("action"), "train_stats")
        finally:
            brain.db.close()

    def test_05_hit_margin_2_5_burst_danger_and_readiness_gate(self) -> None:
        cfg = BotConfig(db_path=self.db_path)
        brain = BotBrain(config=cfg, clock=self.mono, wall_clock=self.wall)
        try:
            self.assertAlmostEqual(HIT_MARGIN, 2.5, places=2)
            brain.db.update_character_vitals(
                char_name="Squishums",
                class_name="Cleric",
                level=15,
                hp_cur=100,
                hp_max=100,
                resource_cur=150,
                resource_max=150,
                deity="Hilorex",
                favor=500,
            )
            brain.db.upsert_mob(
                name="a cave wyrm",
                mob_level=16,
                consider_text="You seem evenly matched.",
            )
            brain.db.insert_boss_fight(
                mob_name="a cave wyrm",
                area="Caverns",
                room_key="500::Cavern::Caverns",
                player_level=15,
                mob_level=16,
                outcome="flee",
                round_damages=[45, 22, 18],
                max_burst=45,
                avg_dpr=22.0,
                rounds=3,
                player_max_hp=100,
            )
            danger = brain.bosses.compute_mob_danger("a cave wyrm")
            self.assertTrue(danger.is_boss_or_hard)
            self.assertTrue(any("hit_margin_exceeded" in r for r in danger.reasons))

            rd = brain.bosses.check_readiness("a cave wyrm")
            self.assertFalse(rd["ready"])
            self.assertTrue(
                any("2.5*expected_burst" in r for r in (rd.get("reasons") or []))
            )
        finally:
            brain.db.close()

    def test_06_favor_hysteresis_and_prefer_easy_planner_routing(self) -> None:
        cfg = BotConfig(db_path=self.db_path)
        brain = BotBrain(config=cfg, clock=self.mono, wall_clock=self.wall)
        try:
            rk_hub = brain.db.upsert_room(
                vnum=1001,
                title="Temple Square",
                area="Town of Blackmoor",
                exits_raw="east west",
                visited=True,
                is_synthetic_vnum=False,
            )
            rk_easy = brain.db.upsert_room(
                vnum=1002,
                title="Sunny Meadow",
                area="Meadows",
                exits_raw="west",
                mobs_seen=["a tiny rabbit"],
                visited=True,
                is_synthetic_vnum=False,
            )
            rk_hard = brain.db.upsert_room(
                vnum=1003,
                title="Ogre Den",
                area="Dark Ridge",
                exits_raw="east",
                mobs_seen=["an ogre brute"],
                visited=True,
                is_synthetic_vnum=False,
            )
            brain.db.upsert_room_exit(rk_hub, "east", to_room_key=rk_easy, verified=True)
            brain.db.upsert_room_exit(rk_easy, "west", to_room_key=rk_hub, verified=True)
            brain.db.upsert_room_exit(rk_hub, "west", to_room_key=rk_hard, verified=True)
            brain.db.upsert_room_exit(rk_hard, "east", to_room_key=rk_hub, verified=True)

            brain.db.upsert_mob(name="a tiny rabbit", mob_level=2)
            brain.db.upsert_mob(name="an ogre brute", mob_level=12, consider_text="Way out of your league.")
            brain.db.upsert_equipped_gear(slot="wielded", item_key="w1", item_name="iron sword", keyword="sword", score=15.0)
            brain.db.upsert_equipped_gear(slot="body", item_key="b1", item_name="leather vest", keyword="vest", score=10.0)
            brain.db.set_inventory_snapshot(
                [
                    {"name": "a red potion", "keyword": "potion"},
                    {"name": "a silver potion", "keyword": "potion"},
                    {"name": "an apple", "keyword": "apple"},
                    {"name": "a waterskin", "keyword": "waterskin"},
                ]
            )

            # Drop favor below tolerated -> hysteresis engages
            brain.db.update_character_vitals(
                char_name="Squishums",
                class_name="Warrior",
                level=11,
                hp_cur=220,
                hp_max=220,
                resource_cur=100,
                resource_max=100,
                mv_cur=150,
                mv_max=150,
                deity="Hilorex",
                favor=-350,
                room_key=rk_hub,
                room_vnum=1001,
                room_title="Temple Square",
                room_area="Town of Blackmoor",
            )
            fav_low = brain.survival.evaluate_favor_hysteresis()
            self.assertTrue(fav_low["needs_favor_recovery"])

            # Still in hysteresis band ("tolerated", rank below "liked") -> stays active
            brain.db.update_character_vitals(favor=-100)
            fav_mid = brain.survival.evaluate_favor_hysteresis()
            self.assertTrue(fav_mid["needs_favor_recovery"])

            # Verify TaskPlanner routes to easy rabbit instead of unexplored/boss for kill+sac
            task = brain.planner.plan_next_task(brain.db.get_character_state())
            self.assertEqual(task.task_type, "travel")
            self.assertEqual(task.target, rk_easy)
            self.assertIn("Favor recovery", task.reason)

            # Reach "liked" (+800) -> hysteresis clears
            brain.db.update_character_vitals(favor=800)
            fav_hi = brain.survival.evaluate_favor_hysteresis()
            self.assertFalse(fav_hi["needs_favor_recovery"])

            # Race trouble suppresses favor farming even at low favor
            brain.db.update_character_vitals(favor=-400)
            brain.db.set_kv("race_trouble_active", True)
            fav_rt = brain.survival.evaluate_favor_hysteresis()
            self.assertFalse(fav_rt["needs_favor_recovery"])
            self.assertTrue(fav_rt["race_trouble_active"])
        finally:
            brain.db.close()

    def test_07_alignment_drift_safety_soft_max_and_unknown_mob_guard(self) -> None:
        cfg = BotConfig(db_path=self.db_path)
        brain = BotBrain(config=cfg, clock=self.mono, wall_clock=self.wall)
        try:
            brain.db.conn.execute(
                "INSERT OR REPLACE INTO alignment_rules (scope_type, scope_name, min_align, max_align, source_help_topic, updated_at) VALUES ('deity', 'Altrus', -350, 300, 'ALTRUS', '2026-12-26T00:00:00Z')"
            )
            brain.db.conn.commit()
            brain.db.update_character_vitals(
                char_name="Squishums",
                class_name="Ranger",
                deity="Altrus",
                alignment=165,
                level=10,
            )
            # Killing evil mobs pushes alignment up past soft (150) / max (220)
            self.assertFalse(brain.combat.is_mob_alignment_safe("evil"))
            # Unknown alignment is also blocked >= align_soft=150 under tight upper bound
            self.assertFalse(brain.combat.is_mob_alignment_safe(None))
            # Killing good mobs shifts alignment safely back toward center
            self.assertTrue(brain.combat.is_mob_alignment_safe("good"))

            # Verify HuntingManager.is_excluded_mob blocks unknown-alignment mobs in this state
            excl, why = brain.hunting.is_excluded_mob(
                "a shadowy imp",
                brain.db.get_character_state(),
                room_key="1001::Temple::Town",
            )
            self.assertTrue(excl)
            self.assertEqual(why, "alignment_unsafe")
        finally:
            brain.db.close()

    def test_08_step_away_before_recall_scroll_and_combat_scroll_block(self) -> None:
        cfg = BotConfig(db_path=self.db_path)
        brain = BotBrain(config=cfg, clock=self.mono, wall_clock=self.wall)
        try:
            rk_danger = brain.db.upsert_room(vnum=2001, title="Danger Lair", area="Keep", exits_raw="south", visited=True)
            rk_mid = brain.db.upsert_room(vnum=2002, title="Corridor", area="Keep", exits_raw="north south", visited=True)
            rk_safe = brain.db.upsert_room(vnum=2003, title="Quiet Alcove", area="Keep", exits_raw="north", visited=True)
            brain.db.upsert_room_exit(rk_mid, "north", to_room_key=rk_danger, verified=True)
            brain.db.upsert_room_exit(rk_mid, "south", to_room_key=rk_safe, verified=True)
            brain.db.upsert_room_exit(rk_safe, "north", to_room_key=rk_mid, verified=True)

            brain.db.upsert_consumable(
                item_key="itm_scroll_recall",
                item_name="a scroll of recall",
                keyword="recall",
                item_type="scroll",
                role="recall",
                effects=["word of recall"],
                effect_text="recalls you to safety",
                use_verb="recite",
                identified=True,
                count=2,
            )
            brain.db.set_inventory_snapshot([{"name": "a scroll of recall", "keyword": "recall"}])

            sent_cmds: list[str] = []

            async def _tp(cmd: str) -> list[str]:
                sent_cmds.append(cmd)
                if cmd == "south":
                    brain.db.update_character_vitals(room_key=rk_safe, room_vnum=2003, room_title="Quiet Alcove")
                    return ["Quiet Alcove", "[Exits: north]", "[50/100hp 50/100mana 50/100mv Room: <#2003>]>"]
                if cmd.startswith("recite "):
                    return ["You disappear in a flash of light.", "Temple Square", "[Exits: north]", "[50/100hp 50/100mana 50/100mv Room: <#1001>]>"]
                return ["Ok."]

            brain.kill_switch_active = False
            brain.gate._transport_send = _tp

            # 1. Blocked completely if still in combat
            brain.db.update_character_vitals(
                char_name="Squishums",
                class_name="Warrior",
                level=8,
                in_combat=1,
                room_key=rk_mid,
                room_vnum=2002,
                room_area="Keep",
            )
            res_cbt = asyncio.run(
                brain.survival.attempt_recall_escape(
                    allow_plain_recall=False,
                    fled_from_room_key=rk_danger,
                )
            )
            self.assertFalse(res_cbt["recalled"])
            self.assertEqual(res_cbt["reason"], "no_recall_scroll_in_combat")
            self.assertEqual(sent_cmds, [])

            # 2. Out of combat: steps away (south, never north into rk_danger) BEFORE reciting recall scroll
            brain.db.update_character_vitals(in_combat=0, room_key=rk_mid, room_vnum=2002)
            res_ok = asyncio.run(
                brain.survival.attempt_recall_escape(
                    allow_plain_recall=False,
                    fled_from_room_key=rk_danger,
                )
            )
            self.assertTrue(res_ok["recalled"])
            self.assertEqual(sent_cmds[0], "south")
            self.assertTrue(any(c.startswith("recite ") for c in sent_cmds[1:]))
        finally:
            brain.db.close()

    def test_09_offline_progression_lv1_to_100_and_dualclass_remort(self) -> None:
        cfg = BotConfig(db_path=self.db_path, remort_auto_enabled=True)
        brain = BotBrain(config=cfg, clock=self.mono, wall_clock=self.wall)
        try:
            brain.assimilate_repository_knowledge()
            train_body = "The train command is no longer functional."
            brain.db.upsert_help_topic("TRAIN", 1, ["TRAIN"], "TRAIN", body_raw_ansi=train_body, body_plain=train_body)
            self.assertEqual(brain.supplies.required_scroll_int(19), None)
            self.assertEqual(brain.supplies.required_scroll_int(75), 23)
            self.assertEqual(brain.supplies.required_scroll_int(85), 24)
            self.assertEqual(brain.supplies.required_scroll_int(95), 25)

            # Seed connected safe zones spanning Lv 1 -> 100
            hub = brain.db.upsert_room(vnum=3001, title="Blackmoor Square", area="Town of Blackmoor", exits_raw="north east", visited=True)
            z10 = brain.db.upsert_room(vnum=3100, title="Keep Courtyard", area="Hobgoblin Keep", exits_raw="south", mobs_seen=["an orc thief"], visited=True)
            z50 = brain.db.upsert_room(vnum=3500, title="Silverwood Clearing", area="Silverwood Forest", exits_raw="west", mobs_seen=["a silverwood stag"], visited=True)
            brain.db.upsert_room_exit(hub, "north", to_room_key=z10, verified=True)
            brain.db.upsert_room_exit(z10, "south", to_room_key=hub, verified=True)
            brain.db.upsert_room_exit(hub, "east", to_room_key=z50, verified=True)
            brain.db.upsert_room_exit(z50, "west", to_room_key=hub, verified=True)

            brain.db.upsert_area("Hobgoblin Keep", rec_min_level=1, rec_max_level=12, avg_mob_level=6.0)
            brain.db.upsert_area("Silverwood Forest", rec_min_level=40, rec_max_level=65, avg_mob_level=50.0)
            brain.db.upsert_mob(name="an orc thief", mob_level=4)
            brain.db.upsert_mob(name="a silverwood stag", mob_level=50)

            brain.db.upsert_equipped_gear(slot="wield", item_key="w_eq", item_name="steel blade", keyword="blade", score=25.0)
            brain.db.upsert_equipped_gear(slot="body", item_key="b_eq", item_name="plate armor", keyword="plate", score=20.0)
            brain.db.upsert_equipped_gear(slot="head", item_key="h_eq", item_name="steel helm", keyword="helm", score=12.0)
            brain.db.upsert_equipped_gear(slot="legs", item_key="l_eq", item_name="steel greaves", keyword="greaves", score=12.0)
            brain.db.upsert_equipped_gear(slot="arms", item_key="a_eq", item_name="steel vambraces", keyword="vambraces", score=12.0)
            brain.db.upsert_consumable(
                item_key="itm_heal_pot",
                item_name="a healing potion",
                keyword="potion",
                item_type="potion",
                role="heal",
                effects=["heal"],
                effect_text="heals wounds",
                use_verb="quaff",
                identified=True,
                count=6,
            )
            brain.db.upsert_consumable(
                item_key="itm_scroll_rec",
                item_name="a scroll of recall",
                keyword="recall",
                item_type="scroll",
                role="recall",
                effects=["word of recall"],
                effect_text="recalls you to safety",
                use_verb="recite",
                identified=True,
                count=2,
            )
            brain.db.set_inventory_snapshot(
                [
                    {"name": "a healing potion", "keyword": "potion"},
                    {"name": "a scroll of recall", "keyword": "recall"},
                    {"name": "a loaf of bread", "keyword": "bread"},
                    {"name": "a full waterskin", "keyword": "waterskin"},
                ]
            )

            sent_cmds: list[str] = []

            async def _tp(cmd: str) -> list[str]:
                sent_cmds.append(cmd)
                clow = cmd.strip().lower()
                if clow == "remove all":
                    return ["You stop using steel blade."]
                if clow == "dualclass now":
                    return ["Choose your second class from: Angel Demon Cleric Mage Thief", "Enter class name:"]
                if clow in ("cleric", "mage", "thief", "ranger", "paladin"):
                    return ["Are you sure you wish to dualclass? (Y/N)"]
                if clow == "y":
                    return ["You are reborn at level 1! Your previous skills are saved until you re-avatar."]
                return ["Ok."]

            brain.kill_switch_active = False
            brain.gate._transport_send = _tp

            # Step through key DoD checkpoints: Lv 1, 10, 25, 50, 75, 80, 90
            for cp_lvl in (1, 10, 25, 50, 75, 80, 90):
                brain.db.update_character_vitals(
                    char_name="Squishums",
                    class_name="Warrior",
                    race="Human",
                    level=cp_lvl,
                    hp_cur=50 + cp_lvl * 15,
                    hp_max=50 + cp_lvl * 15,
                    resource_cur=50 + cp_lvl * 5,
                    resource_max=50 + cp_lvl * 5,
                    mv_cur=150,
                    mv_max=150,
                    practice_points=0,
                    room_key=hub,
                    room_vnum=3001,
                    room_title="Blackmoor Square",
                    room_area="Town of Blackmoor",
                )
                unlocked = brain.skills.get_unlocked_skills_for_character(
                    class_name="Warrior", level=cp_lvl, char_name="Squishums"
                )
                self.assertGreater(len(unlocked), 0, f"No assimilated Warrior skills unlocked at Lv {cp_lvl}")
                planned = brain.planner.plan_next_task(brain.db.get_character_state())
                self.assertIn(planned.task_type, ("travel", "hunt", "mastery", "quest", "skills"))
                if cp_lvl == 10:
                    dest = brain.hunting.find_mob_room_destination(brain.db.get_character_state())
                    self.assertIsNotNone(dest)
                    self.assertEqual(dest["area"], "Hobgoblin Keep")
                elif cp_lvl == 50:
                    dest = brain.hunting.find_mob_room_destination(brain.db.get_character_state())
                    self.assertIsNotNone(dest)
                    self.assertEqual(dest["area"], "Silverwood Forest")

            # Lv 100 triggers autonomous dualclass remort (excluding Angel/Demon)
            brain.db.update_character_vitals(level=100, hp_cur=1600, hp_max=1600, mv_cur=300, mv_max=300)
            t100 = brain.planner.plan_next_task(brain.db.get_character_state())
            self.assertEqual(t100.task_type, "mastery")
            self.assertEqual((t100.metadata or {}).get("action"), "execute_remort")

            m_res = asyncio.run(
                brain.mastery.execute_mastery_task(
                    "execute_remort",
                    dict(t100.metadata or {}),
                    target=t100.target,
                )
            )
            self.assertTrue(m_res["ok"])
            self.assertEqual(m_res["skill_max_penalty_pct"], 10)
            self.assertNotIn(m_res["second_class"].lower(), ("angel", "demon", "warrior"))
            self.assertEqual(int(brain.db.get_character_state()["level"]), 1)
            self.assertIn("dualclass now", sent_cmds)
        finally:
            brain.db.close()

    def test_10_dec26_cartobot_9139_delta_claims_and_source_ledger(self) -> None:
        cfg = BotConfig(db_path=self.db_path)
        brain = BotBrain(config=cfg, clock=self.mono, wall_clock=self.wall)
        try:
            res = cb_imp.import_cartobot_bundle(brain.knowledge, observed_at_utc=self.wall())
            self.assertTrue(res["cartobot_3_present"])
            self.assertEqual(res["bundle_hash"], "23fa681d32e48fb683243a11c573c7abf35ce71676510c53c0703381f0c93fee")
            self.assertEqual(res["importer_version"], cb_imp.CARTOBOT_IMPORTER_VERSION)
            claims = cb_imp.query_imported_cartobot_knowledge(brain.knowledge, limit=500)
            keys = {((c.get("metadata") or {}).get("import_key")) for c in claims}
            for expected_key in (
                "cb_ast_stomach_potion_cap",
                "cb_ast_gear_wear_and_numbered_repair",
                "cb_ast_warmup_cramps_disambiguation",
                "cb_ast_move_refusal_and_kill_answer",
                "cb_world_daikomu_and_fillers_l80",
            ):
                self.assertIn(expected_key, keys)
        finally:
            brain.db.close()

    def test_11_stomach_cap_combat_potion_refusal_preserves_count_and_flees(self) -> None:
        cfg = BotConfig(db_path=self.db_path)
        brain = BotBrain(config=cfg, clock=self.mono, wall_clock=self.wall)
        try:
            brain.kill_switch_active = False
            sent: list[str] = []

            async def _tp(cmd: str) -> list[str]:
                sent.append(cmd)
                clow = cmd.strip().lower()
                if clow.startswith("drink fountain"):
                    return ["You take a long thirst quenching drink."]
                if clow.startswith("quaff"):
                    return ["Your stomach cannot contain any more."]
                if clow == "flee":
                    return ["You flee from combat!", "Town Square", "Exits: north south"]
                return ["Ok."]

            brain.gate._transport_send = _tp
            r_sq = brain.db.upsert_room(3001, "Town Square", "Town of Blackmoor", visited=True)
            r_n = brain.db.upsert_room(3002, "North Gate", "Town of Blackmoor", visited=True)
            brain.db.upsert_room_exit(r_sq, "north", to_room_key=r_n, to_vnum=3002, verified=True)
            brain.db.update_character_vitals(
                char_name="Squishums",
                class_name="Warrior",
                level=70,
                hp_cur=250,
                hp_max=1000,
                mv_cur=200,
                mv_max=200,
                room_key=r_sq,
                room_vnum=3001,
                room_area="Town of Blackmoor",
                in_combat=True,
            )
            # Fountain sets thirst ~49 -> 0 potion headroom
            d_res = asyncio.run(
                brain.survival.satisfy_thirst(room_lines=["A stone fountain stands here."], inventory_lines=[])
            )
            self.assertTrue(d_res.satisfied)
            self.assertEqual(brain.survival.get_potion_room(), 0)
            self.assertEqual(brain.survival.can_start_potion_round(4), (False, 0))

            # Advance 5 * 210s -> thirst drops below 44 -> 4 potion slots open
            self.mono.advance(1100.0)
            self.wall.advance(1100.0)
            can_go, room_slots = brain.survival.can_start_potion_round(4)
            self.assertTrue(can_go)
            self.assertGreaterEqual(room_slots, 4)

            # Seed potion ONLY (count=3) and simulate unexpected meal/stomach refusal in combat
            brain.db.upsert_consumable(
                item_key="potion_of_heal",
                item_name="a potion of heal",
                keyword="heal",
                item_type="potion",
                role="healing",
                effects=["heal"],
                effect_text="restores 100 hp",
                use_verb="quaff",
                identified=True,
                needs_verification=False,
                count=3,
            )
            u_res = asyncio.run(brain.supplies.use_consumable("potion_of_heal", in_combat=True))
            self.assertFalse(u_res["used"])
            self.assertTrue(u_res.get("stomach_full"))
            # Potion count must NOT decrement when refused
            row = next(r for r in brain.db.get_all_consumables() if r["item_key"] == "potion_of_heal")
            self.assertEqual(int(row["count"]), 3)
            self.assertIsNone(brain.supplies.select_combat_heal_consumable(hp_cur=250, expected_burst=50))

            # Wait 61s backoff, clear refused timer at cap=48 -> verify CombatEngine falls through to flee on refusal
            self.mono.advance(65.0)
            self.wall.advance(65.0)
            brain.db.set_kv("stomach_state", {"thirst": 47.0, "updated_utc": self.wall()})
            brain.combat._ensure_fight("the ninja leader", target_kw="ninja")
            brain.combat.feed_line("<250/1000hp 200/200mv >")
            brain.combat.feed_line("the ninja leader mauls you.")
            sent.clear()
            step_res = asyncio.run(
                brain.combat.run_combat_step("ninja", [], mob_name="the ninja leader")
            )
            self.assertEqual(step_res["action"], "flee")
            self.assertIn("flee", sent)
            row_after = next(r for r in brain.db.get_all_consumables() if r["item_key"] == "potion_of_heal")
            self.assertEqual(int(row_after["count"]), 3)

            # Scrolls do NOT share the potion stomach cap -> heal scroll still chosen
            brain.db.upsert_consumable(
                item_key="scroll_of_heal",
                item_name="a scroll of heal",
                keyword="scroll",
                item_type="scroll",
                role="healing",
                effects=["heal"],
                effect_text="restores 100 hp",
                use_verb="recite",
                identified=True,
                needs_verification=False,
                count=2,
            )
            picked = brain.supplies.select_combat_heal_consumable(hp_cur=250, expected_burst=50)
            self.assertIsNotNone(picked)
            self.assertEqual(picked["item_type"], "scroll")
        finally:
            brain.db.close()

    def test_12_scroll_potion_food_exclusion_and_move_refusal_vs_ambient_fighting(self) -> None:
        cfg = BotConfig(db_path=self.db_path)
        brain = BotBrain(config=cfg, clock=self.mono, wall_clock=self.wall)
        try:
            brain.kill_switch_active = False
            # Add "roll" as a known food keyword so "scroll" would match if unguarded
            brain.db.upsert_food_item("a dinner roll", "roll", "seed")
            brain.survival.learn_food_if_eaten("a scroll of detect invisibility", "scroll", source="test")
            foods = {f["name"].lower() for f in brain.db.get_food_items()}
            self.assertNotIn("scroll of detect invisibility", foods)

            matches = brain.survival.match_foods_in_lines(
                ["a scroll of detect invisibility", "a potion of healing", "a fresh dinner roll"]
            )
            matched_names = [m["name"].lower() for m in matches]
            self.assertEqual(matched_names, ["a dinner roll"])

            # Move refusal "not ready to go" vs ambient "before the fighting starts"
            r1 = brain.db.upsert_room(10562, "Gate Approach", "Outside High Keep", visited=True)
            r2 = brain.db.upsert_room(10563, "High Keep Gate", "High Keep", visited=True)
            r_amb = brain.db.upsert_room(16893, "Market Street", "Town of Blackmoor", visited=True)
            r_bank = brain.db.upsert_room(16894, "Blackmoor Bank", "Town of Blackmoor", visited=True)
            brain.db.upsert_room_exit(r1, "north", to_room_key=r2, to_vnum=10563, verified=True)
            brain.db.upsert_room_exit(r_amb, "east", to_room_key=r_bank, to_vnum=16894, verified=True)

            async def _move_tp(cmd: str) -> list[str]:
                st_cur = brain.db.get_character_state()
                if st_cur.get("room_vnum") == 10562:
                    return ["You are not ready to go down that path."]
                return ["a stray dog growls at someone. Better leave the room before the fighting starts."]

            brain.gate._transport_send = _move_tp
            brain.db.update_character_vitals(
                char_name="Squishums", level=20, room_vnum=10562, room_key=r1
            )
            res_gate = asyncio.run(brain.gate.send("north", cooldown_key="move:test1"))
            self.assertEqual(res_gate.outcome, "refused_move")
            ex_keep = next(e for e in brain.db.get_room_exits(r1) if e["direction"] == "north")
            self.assertEqual(ex_keep["blocked_reason"], "level_restriction")
            self.assertEqual(int(ex_keep["is_permanent"] or 0), 0)

            brain.db.update_character_vitals(room_vnum=16893, room_key=r_amb)
            res_amb = asyncio.run(brain.gate.send("east", cooldown_key="move:test2"))
            self.assertEqual(res_amb.outcome, "ok")
            ex_bank = next(e for e in brain.db.get_room_exits(r_amb) if e["direction"] == "east")
            self.assertIsNone(ex_bank["blocked_reason"])
        finally:
            brain.db.close()

    def test_13_gear_wear_conditions_numbered_repair_and_severe_boss_gate(self) -> None:
        cfg = BotConfig(db_path=self.db_path)
        brain = BotBrain(config=cfg, clock=self.mono, wall_clock=self.wall)
        try:
            brain.kill_switch_active = False
            worn = brain.equipment.parse_equipment_output(
                [
                    "You are using:",
                    "<worn around neck>  (in great need of repair) (Magical) an obsidian gorget",
                    "<worn around neck>  (Magical) an obsidian gorget",
                    "<worn as shield>    (in need of repair) an elven shield",
                    "<wielded>           (Glowing) a steel broadsword",
                ]
            )
            self.assertEqual(worn["neck"], "an obsidian gorget")
            self.assertEqual(worn["neck_2"], "an obsidian gorget")
            self.assertEqual(worn["shield"], "an elven shield")
            self.assertTrue(bool(brain.db.get_kv("repair_needed")))
            self.assertTrue(bool(brain.db.get_kv("repair_severe")))

            # Severe gear wear blocks risky boss engagement until repaired
            r_town = brain.db.upsert_room(16948, "Orun's Smithy", "Knat", visited=True)
            r_exit = brain.db.upsert_room(16949, "Smithy Road", "Knat", visited=True)
            brain.db.upsert_room_exit(r_town, "south", to_room_key=r_exit, to_vnum=16949, verified=True)
            brain.db.upsert_knat_entity(
                entity_key="blacksmith::16948",
                name="Orun",
                role="blacksmith",
                room_key=r_town,
                room_vnum=16948,
            )
            brain.db.update_character_vitals(
                char_name="Squishums",
                class_name="Warrior",
                level=70,
                hp_cur=1200,
                hp_max=1200,
                room_key=r_town,
                room_vnum=16948,
                room_area="Knat",
            )
            brain.db.upsert_mob(name="the ninja leader", mob_level=72, consider_text="You seem evenly matched.")
            brain.db.upsert_skill("Warrior", "Skill", 10, "rescue", 95)
            brain.db.upsert_consumable(
                item_key="heal_sc",
                item_name="a scroll of heal",
                keyword="scroll",
                item_type="scroll",
                role="healing",
                effects=["heal"],
                effect_text="heals 100",
                use_verb="recite",
                identified=True,
                needs_verification=False,
                count=3,
            )
            readiness_bad = brain.bosses.check_readiness("the ninja leader", target_room_key=r_town)
            self.assertFalse(readiness_bad["ready"])
            self.assertIn("repair_severe", readiness_bad["failed_checks"])

            cmds: list[str] = []

            async def _smith_tp(cmd: str) -> list[str]:
                cmds.append(cmd)
                clow = cmd.strip().lower()
                if clow.startswith("remove "):
                    return [f"You stop using a{'n' if 'gorget' in clow else ''} {clow.split()[-1]}."]
                if clow.startswith("repair "):
                    return ["Orun repairs it and charges you 250 copper coins."]
                if clow.startswith("wear "):
                    return [f"You wear {clow.split()[-1]}."]
                return ["Ok."]

            brain.gate._transport_send = _smith_tp
            svc_res = asyncio.run(brain.knat_survey.visit_knat_service("blacksmith", mapper=brain.mapper))
            self.assertTrue(svc_res["ok"])
            self.assertEqual(svc_res["mended"], 3)
            self.assertIn("repair gorget", cmds)
            self.assertIn("repair 2.gorget", cmds)
            self.assertIn("repair shield", cmds)
            self.assertEqual(cmds.count("remove gorget"), 2)
            self.assertEqual(cmds.count("wear gorget"), 2)
            self.assertFalse(bool(brain.db.get_kv("repair_needed")))
            self.assertFalse(bool(brain.db.get_kv("repair_severe")))
        finally:
            brain.db.close()

    def test_14_warmup_cramps_active_vs_cooled_down_and_round_xp_taper(self) -> None:
        cfg = BotConfig(db_path=self.db_path)
        brain = BotBrain(config=cfg, clock=self.mono, wall_clock=self.wall)
        try:
            brain.db.update_character_vitals(char_name="Squishums", class_name="Warrior", level=70, hp_cur=1000, hp_max=1000)
            brain.db.upsert_skill("Warrior", "Skill", 5, "warmup", 95)
            brain.db.upsert_character_skill(
                char_name="Squishums",
                class_name="Warrior",
                skill_type="Skill",
                skill_name="warmup",
                unlocked_level=5,
                current_pct=95,
                adept_pct=95,
                category="combat",
            )
            scripted = iter(
                [
                    ["You launch yourself into a series of warm-up exercises but you develop cramps in your side."],
                    ["You launch yourself into a series of rigorous warm-up exercises."],
                    ["You launch yourself into a series of warm-up exercises but you develop cramps in your side."],
                    ["You launch yourself into a series of warm-up exercises but you develop cramps in your side."],
                ]
            )
            brain.kill_switch_active = False
            brain.gate._transport_send = lambda _c: asyncio.sleep(0, result=next(scripted))

            # 1. Fresh failure cramps -> 60s
            r1 = asyncio.run(brain.skills.use_frenzy_warcry(command="warmup"))
            self.assertFalse(r1["activated"])
            self.assertEqual(r1["cooldown_sec"], 60.0)
            self.mono.advance(61.0)
            self.wall.advance(61.0)

            # 2. Success -> 14400s + marks warmup_active=True
            r2 = asyncio.run(brain.skills.use_frenzy_warcry(command="warmup"))
            self.assertTrue(r2["activated"])
            self.assertEqual(r2["cooldown_sec"], 14400.0)
            self.assertTrue(bool(brain.db.get_kv("skills:warmup_active")))

            # 3. Clear timer simulating restart/re-probe while active -> cramps yields 3600s backoff!
            brain.db.set_kv("skills:warmup_cooldown_until_utc", None)
            brain.db.set_kv("skills:warmup_max_hp", None)
            r3 = asyncio.run(brain.skills.use_frenzy_warcry(command="warmup"))
            self.assertFalse(r3["activated"])
            self.assertTrue(r3.get("already_active"))
            self.assertEqual(r3["cooldown_sec"], 3600.0)

            # 4. Wear-off cue sets warm_off=True -> next cramps retries in 60s!
            brain.combat.feed_line("Your muscles have cooled down.")
            self.assertTrue(bool(brain.db.get_kv("skills:warmup_off")))
            r4 = asyncio.run(brain.skills.use_frenzy_warcry(command="warmup"))
            self.assertFalse(r4["activated"])
            self.assertFalse(r4.get("already_active"))
            self.assertEqual(r4["cooldown_sec"], 60.0)

            # 5. fight.c xp_compute taper check
            self.assertAlmostEqual(brain.hunting.compute_round_xp_taper(69, 66), 1.0, places=6)
            self.assertAlmostEqual(brain.hunting.compute_round_xp_taper(69, 67), 12.0 / 13.0, places=6)
            self.assertAlmostEqual(brain.hunting.compute_round_xp_taper(69, 68), 11.0 / 13.0, places=6)
            self.assertAlmostEqual(brain.hunting.compute_round_xp_taper(80, 77), 1.0, places=6)
        finally:
            brain.db.close()


if __name__ == "__main__":
    unittest.main()
