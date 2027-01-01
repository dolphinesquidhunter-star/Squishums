"""Tests for dynamic, goal-driven Needs Assessment and opportunistic Hilorex bootstrap."""

from __future__ import annotations

import asyncio
import json
import logging
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from dod_bot_pkg.bootstrap import BootstrapManager
from dod_bot_pkg.catalogue import CatalogueManager
from dod_bot_pkg.combat import CombatEngine
from dod_bot_pkg.command_gate import CommandGate
from dod_bot_pkg.config import BotConfig
from dod_bot_pkg.db import BotDatabase
from dod_bot_pkg.equipment import EquipmentManager
from dod_bot_pkg.hunting import HuntingManager
from dod_bot_pkg.mapper import WorldMapper
from dod_bot_pkg.orchestrator import BotOrchestrator
from dod_bot_pkg.planner import TaskPlanner
from dod_bot_pkg.quests import QuestManager
from dod_bot_pkg.skills import SkillsManager
from dod_bot_pkg.supplies import SuppliesManager
from dod_bot_pkg.survival import SurvivalPlanner


class _FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.t = float(start)

    def __call__(self) -> float:
        return self.t

    def advance(self, sec: float) -> float:
        self.t += float(sec)
        return self.t


class _CaptureHandler(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.messages: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.messages.append(record.getMessage())


class DynamicNeedsAssessmentTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.clock = _FakeClock(1000.0)
        self.db = BotDatabase(str(self.tmp_dir / "needs.db"))

    def tearDown(self) -> None:
        self.db.close()
        self._tmp.cleanup()

    def test_naked_lv1_in_hilorex_abbr_exits_sync_room_and_gurg_gt_45s_retry(self) -> None:
        # FAKE_MUD_FIXTURE: Hilorex rooms with abbreviated `ne` / `sw` exits and 2 failed Gurg attempts (>60s)
        r_magic = self.db.upsert_room(1729, "Magical Room", "Academy of Hilorex", description="Mana regenerates fast here.", visited=True)
        r_avatar = self.db.upsert_room(1730, "Avatar of Hilorex", "Academy of Hilorex", description="The Avatar of Hilorex watches.", visited=True)
        r_chest = self.db.upsert_room(1731, "Plain Underground Room, before the Smithy", "Academy of Hilorex", description="Smoke drifts from the smithy. A chest full of armor lies open.", visited=True)
        r_smithy = self.db.upsert_room(1732, "Hilorex's Smithy", "Academy of Hilorex", description="A huge Cyclopean blacksmith is here forging weapons.", visited=True)
        r_outer = self.db.upsert_room(1713, "Hidden Tunnel", "Hobgoblin Keep", description="A narrow tunnel beneath the keep.", visited=True)
        r_west = self.db.upsert_room(1605, "Southeast Outer Courtyard", "Hobgoblin Keep", description="Orc thieves patrol the southeast courtyard.", visited=True)

        self.db.upsert_room_exit(from_room_key=r_magic, direction="ne", to_room_key=r_avatar, to_vnum=1730, verified=True)
        self.db.upsert_room_exit(from_room_key=r_avatar, direction="sw", to_room_key=r_magic, to_vnum=1729, verified=True)
        self.db.upsert_room_exit(from_room_key=r_avatar, direction="ne", to_room_key=r_chest, to_vnum=1731, verified=True)
        self.db.upsert_room_exit(from_room_key=r_chest, direction="sw", to_room_key=r_avatar, to_vnum=1730, verified=True)
        self.db.upsert_room_exit(from_room_key=r_chest, direction="ne", to_room_key=r_smithy, to_vnum=1732, verified=True)
        self.db.upsert_room_exit(from_room_key=r_smithy, direction="sw", to_room_key=r_chest, to_vnum=1731, verified=True)
        self.db.upsert_room_exit(from_room_key=r_avatar, direction="up", to_room_key=r_outer, to_vnum=1713, verified=True)
        self.db.upsert_room_exit(from_room_key=r_outer, direction="down", to_room_key=r_avatar, to_vnum=1730, verified=True)
        self.db.upsert_room_exit(from_room_key=r_outer, direction="west", to_room_key=r_west, to_vnum=1605, verified=True)
        self.db.upsert_room_exit(from_room_key=r_west, direction="east", to_room_key=r_outer, to_vnum=1713, verified=True)
        self.db.conn.execute(
            "UPDATE rooms SET mobs_seen_json = ? WHERE room_key = ?",
            (json.dumps(["An orc thief is sneaking around here."]), r_west),
        )

        self.db.update_character_vitals(
            char_name="Newbie",
            class_name="Warrior",
            level=1,
            hp_cur=40,
            hp_max=40,
            resource_type="mana",
            resource_cur=100,
            resource_max=100,
            mv_cur=100,
            mv_max=100,
            room_key=r_magic,
            room_vnum=1729,
            room_title="Magical Room",
            room_area="Academy of Hilorex",
            practice_points=0,
        )
        self.db.set_kv("hilorex_say_no_done", True)

        smithy_asks = [0]
        gurg_weapon_given = [False]
        weapon_wielded = [False]
        bow_sent = [False]
        cmds_sent: list[str] = []

        async def fake_sleep(dur: float) -> None:
            self.clock.advance(dur)

        async def fake_transport(cmd: str) -> list[str]:
            cmds_sent.append(cmd)
            st = self.db.get_character_state()
            vnum = st.get("room_vnum")
            if cmd == "help start":
                return ["Say I need a weapon to Gurg, bow to Hilorex."]
            if cmd == "help slash":
                return ["Slash skill covers swords."]
            if cmd == "help recall":
                return ["Syntax: recall | recall set (1 -- Hilorex)"]
            if cmd == "recall set":
                return ["Choose recall: 1 -- Hilorex, 2 -- Knat"]
            if cmd == "1":
                return ["Recall point set to: 1 -- Hilorex."]
            if cmd == "bow":
                bow_sent[0] = True
                return ["You bow deeply before the Avatar of Hilorex."]
            if cmd == "look":
                if vnum == 1729:
                    return ["Magical Room", "Mana regenerates fast here.", "Exits: ne."]
                if vnum == 1730:
                    return ["Avatar of Hilorex", "The Avatar of Hilorex watches.", "Exits: ne sw up."]
                if vnum == 1731:
                    return ["Plain Underground Room, before the Smithy", "A chest full of armor lies open.", "Exits: ne sw."]
                if vnum == 1732:
                    return ["Hilorex's Smithy", "A huge Cyclopean blacksmith is here forging weapons.", "Exits: sw."]
                if vnum == 1713:
                    return ["Hidden Tunnel", "A narrow tunnel beneath the keep.", "Exits: down west."]
                if vnum == 1605:
                    return ["Southeast Outer Courtyard", "An orc thief is sneaking around here.", "Exits: east."]
            if cmd in ("northeast", "ne"):
                if vnum == 1729:
                    self.db.update_character_vitals(room_key=r_avatar, room_vnum=1730, room_title="Avatar of Hilorex")
                    return ["Avatar of Hilorex", "The Avatar of Hilorex watches.", "Exits: ne sw up."]
                if vnum == 1730:
                    self.db.update_character_vitals(room_key=r_chest, room_vnum=1731, room_title="Plain Underground Room, before the Smithy")
                    return ["Plain Underground Room, before the Smithy", "A chest full of armor lies open.", "Exits: ne sw."]
                if vnum == 1731:
                    self.db.update_character_vitals(room_key=r_smithy, room_vnum=1732, room_title="Hilorex's Smithy")
                    return ["Hilorex's Smithy", "A huge Cyclopean blacksmith is here forging weapons.", "Exits: sw."]
            if cmd in ("southwest", "sw"):
                if vnum == 1732:
                    self.db.update_character_vitals(room_key=r_chest, room_vnum=1731)
                    return ["Plain Underground Room, before the Smithy", "Exits: ne sw."]
                if vnum == 1731:
                    self.db.update_character_vitals(room_key=r_avatar, room_vnum=1730)
                    return ["Avatar of Hilorex", "Exits: ne sw up."]
            if cmd == "up" and vnum == 1730:
                self.db.update_character_vitals(room_key=r_outer, room_vnum=1713, room_area="Hobgoblin Keep", room_title="Hidden Tunnel")
                return ["Hidden Tunnel", "A narrow tunnel beneath the keep.", "Exits: down west."]
            if cmd == "west" and vnum == 1713:
                self.db.update_character_vitals(room_key=r_west, room_vnum=1605, room_area="Hobgoblin Keep", room_title="Southeast Outer Courtyard")
                return ["Southeast Outer Courtyard", "An orc thief is sneaking around here.", "Exits: east."]
            if cmd == "look in chest":
                return [
                    "a chest of armor contains:",
                    "     (2) leather leggings",
                    "     (2) an iron breastplate",
                ]
            if cmd.startswith("get "):
                return [f"You get {cmd.split()[1]} from a chest of armor."]
            if cmd.startswith("wear "):
                return ["You wear it."]
            if cmd == "say I need a weapon":
                smithy_asks[0] += 1
                if smithy_asks[0] < 3:
                    return ["Gurg grunts and keeps hammering."]
                gurg_weapon_given[0] = True
                return ["Gurg hands you a steel longsword."]
            if cmd == "inventory":
                return ["You are carrying:", "  a steel longsword"] if gurg_weapon_given[0] else ["You are carrying:"]
            if cmd.startswith("wield "):
                weapon_wielded[0] = True
                return ["You wield a steel longsword."]
            if cmd == "equipment":
                eq_lines = [
                    "You are using:",
                    "<worn on body>      an iron breastplate",
                    "<worn on legs>      leather leggings",
                ]
                if weapon_wielded[0]:
                    eq_lines.append("<wielded>           a steel longsword")
                return eq_lines
            if cmd.startswith("examine "):
                return ["a steel longsword is a slash weapon."]
            if cmd.startswith("consider "):
                return ["The orc thief is an easy match for you."]
            if cmd.startswith("kill "):
                self.db.record_kill("orc thief", r_west, 1605, "Hobgoblin Keep", xp_gained=100, time_to_kill_sec=4.0)
                return ["The orc thief is DEAD!!", "You receive 100 experience points."]
            return ["Ok."]

        gate = CommandGate(self.db, fake_transport, clock=self.clock)
        surv = SurvivalPlanner(self.db, gate, clock=self.clock)
        skills = SkillsManager(self.db, gate, surv)
        cat = CatalogueManager(self.db, gate, surv, clock=self.clock)
        eq = EquipmentManager(self.db, gate, surv, catalogue=cat, clock=self.clock)
        mapper = WorldMapper(self.db, gate, clock=self.clock, catalogue=cat)
        sync_calls = [0]
        orig_sync = mapper.sync_current_room

        async def tracked_sync(*args: Any, **kwargs: Any) -> Any:
            sync_calls[0] += 1
            return await orig_sync(*args, **kwargs)

        mapper.sync_current_room = tracked_sync  # type: ignore[method-assign]
        boot = BootstrapManager(
            self.db,
            gate,
            mapper,
            eq,
            skills,
            surv,
            clock=self.clock,
            sleep_fn=fake_sleep,
            step_timeout_sec=45.0,
            report_path=str(self.tmp_dir / "boot_rep.txt"),
        )
        combat = CombatEngine(self.db, gate, surv, cat, clock=self.clock)
        hunting = HuntingManager(self.db, gate, combat=combat, skills=skills)
        planner = TaskPlanner(self.db, surv, combat, skills, eq, mapper=mapper, catalogue=cat, hunting=hunting, bootstrap=boot)
        orch = BotOrchestrator(
            db=self.db,
            gate=gate,
            survival=surv,
            combat=combat,
            skills=skills,
            equipment=eq,
            mapper=mapper,
            catalogue=cat,
            planner=planner,
            bootstrap=boot,
            hunting=hunting,
            clock=self.clock,
        )

        cap = _CaptureHandler()
        orch_lg = logging.getLogger("dod_orchestrator")
        orch_lg.addHandler(cap)
        prev_lvl = orch_lg.level
        orch_lg.setLevel(logging.INFO)
        try:
            initial_needs = planner.assess_needs(self.db.get_character_state())
            self.assertEqual(initial_needs["gear_action"], "hilorex_opportunistic")
            self.assertEqual(initial_needs["recommended_goal"], "gear_up")
            self.assertGreaterEqual(boot._effective_step_timeout("starter_smithy"), 90.0)
            self.assertGreaterEqual(boot._effective_step_timeout("starter_chest"), 180.0)

            orch.start("#botstart")
            saw_leveling = False
            for _ in range(15):
                res = asyncio.run(orch.step_once())
                if res.get("task") in ("travel", "hunting"):
                    saw_leveling = True
                    if res.get("task") == "hunting":
                        break

            self.assertTrue(bool(self.db.get_kv("bootstrap_done")))
            self.assertGreaterEqual(sync_calls[0], 1)
            self.assertTrue(bow_sent[0])
            self.assertEqual(smithy_asks[0], 3)
            # The opportunistic room fallback must defer to the completed
            # bootstrap weapon step rather than issuing a fourth Gurg request.
            self.assertIsNone(asyncio.run(orch._run_starter_room_equipment_action(self.db.get_character_state())))
            self.assertEqual(smithy_asks[0], 3)
            self.assertEqual(self.db.get_kv("recall_choice"), {"option": "1 -- Hilorex", "command": "recall set -> 1"})
            return_row = self.db.get_bootstrap_step("return_to_avatar")
            self.assertEqual(return_row["status"], "done")
            self.assertIn("southwest -> southwest", return_row["reason"])
            weapon_idx = cmds_sent.index("wield longsword")
            backtrack_indices = [
                i for i, cmd in enumerate(cmds_sent)
                if i > weapon_idx and cmd == "southwest"
            ]
            self.assertGreaterEqual(len(backtrack_indices), 2)
            up_idx = cmds_sent.index("up", backtrack_indices[1] + 1)
            west_idx = cmds_sent.index("west", up_idx + 1)
            kill_idx = cmds_sent.index("kill thief", west_idx + 1)
            self.assertLess(up_idx, west_idx)
            self.assertLess(west_idx, kill_idx)
            self.assertTrue(saw_leveling)

            post_needs = planner.assess_needs(self.db.get_character_state())
            self.assertTrue(post_needs["gear_satisfied"])
            self.assertEqual(post_needs["recommended_goal"], "leveling")
            needs_logs = [m for m in cap.messages if m.startswith("[NEEDS]")]
            self.assertGreaterEqual(len(needs_logs), 2)
            self.assertIn("missing_weapon", needs_logs[0])
            self.assertNotIn("missing_weapon", needs_logs[-1])
        finally:
            orch_lg.removeHandler(cap)
            orch_lg.setLevel(prev_lvl)

    def test_level2_keep_uses_safe_cartobot_frontier_when_area_readiness_is_unsafe(self) -> None:
        current_key = self.db.upsert_room(
            1605,
            "Southeast Outer Courtyard",
            "Hobgoblin Keep",
            description="The southeast courtyard opens onto the keep.",
            exits_raw="Exits: north east west",
            visited=True,
        )
        self.db.upsert_area(
            "Hobgoblin Keep",
            raw_line="(avg mob level 11, recommended 1-5)",
            level_range="1-5",
            avg_mob_level=11,
            rec_min_level=1,
            rec_max_level=5,
        )
        for vnum, name, flags, visits, exits in (
            (1604, "Southern Outer Courtyard", "", 7160, "north east south west"),
            (1606, "Northeast Outer Courtyard", "danger", 2772, "south west"),
            (1603, "Southern Outer Courtyard", "", 9165, "north east south west"),
        ):
            self.db.upsert_cartobot_room(
                vnum=vnum,
                name=name,
                area="Hobgoblin Keep",
                flags=flags,
                visits=visits,
                raw_exits=exits,
            )
        for from_vnum, direction, to_vnum in (
            (1605, "west", 1604),
            (1605, "north", 1606),
            (1604, "west", 1603),
        ):
            self.db.upsert_cartobot_exit(
                from_vnum=from_vnum,
                direction=direction,
                to_vnum=to_vnum,
            )

        self.db.update_character_vitals(
            char_name="Testi",
            class_name="Warrior",
            level=2,
            hp_cur=50,
            hp_max=50,
            resource_type="mana",
            resource_cur=50,
            resource_max=50,
            mv_cur=100,
            mv_max=100,
            room_key=current_key,
            room_vnum=1605,
            room_title="Southeast Outer Courtyard",
            room_area="Hobgoblin Keep",
            inventory_count=0,
            carrying_max=50,
            practice_points=0,
            train_points=0,
        )
        self.db.set_kv("bootstrap_done", True)
        self.db.set_kv("starter_chest_processed", True)
        self.db.upsert_equipped_gear(
            slot="wield", item_key="mace", item_name="a gleaming mace", keyword="mace", score=20.0
        )
        self.db.upsert_equipped_gear(
            slot="body", item_key="armor", item_name="an iron breastplate", keyword="breastplate", score=10.0
        )
        self.db.upsert_equipped_gear(
            slot="legs", item_key="leggings", item_name="leather leggings", keyword="leggings", score=5.0
        )

        gate = CommandGate(self.db, lambda _command: asyncio.sleep(0, result=[]), clock=self.clock)
        survival = SurvivalPlanner(self.db, gate, clock=self.clock)
        skills = SkillsManager(self.db, gate, survival)
        catalogue = CatalogueManager(self.db, gate, survival)
        equipment = EquipmentManager(self.db, gate, survival, catalogue=catalogue)
        mapper = WorldMapper(self.db, gate, clock=self.clock, catalogue=catalogue)
        combat = CombatEngine(self.db, gate, survival, catalogue, clock=self.clock)
        hunting = HuntingManager(self.db, gate, combat=combat, skills=skills)

        class UnsafeAreaReadiness:
            def evaluate_area_for_mapping(self, _area: str) -> Any:
                return SimpleNamespace(safe=False, reasons=["avg_mob_level_too_high"])

        planner = TaskPlanner(
            self.db,
            survival,
            combat,
            skills,
            equipment,
            mapper=mapper,
            catalogue=catalogue,
            hunting=hunting,
            area_readiness=UnsafeAreaReadiness(),
        )
        state = self.db.get_character_state()
        chosen = planner._find_local_starter_cartobot_frontier(state)
        self.assertIsNotNone(chosen)
        self.assertEqual(chosen["vnum"], 1604)
        self.assertEqual(chosen["path"][0][0], "west")
        self.assertNotEqual(chosen["vnum"], 1606)

        # The local room has no live mob yet, so the bot should move west
        # to the nearest safe room rather than selecting the remote zone.
        plan = planner.plan_next_task(state)
        self.assertEqual(plan.task_type, "travel", plan)
        self.assertEqual((plan.metadata or {}).get("action"), "relocate_zone", plan)
        self.assertEqual((plan.metadata or {}).get("starter_keep_frontier", {}).get("vnum"), 1604)
        self.assertEqual((plan.metadata or {}).get("path")[0][0], "west")

        # Once the new room is observed and it contains an allowed target, that
        # local mob must beat the fake remote bottleneck recommendation.
        target_key = self.db.upsert_room(
            1604,
            "Southern Outer Courtyard",
            "Hobgoblin Keep",
            description="An orc thief is sneaking around here.",
            visited=True,
        )
        self.db.conn.execute(
            "UPDATE rooms SET mobs_seen_json = ? WHERE room_key = ?",
            (json.dumps(["An orc thief is sneaking around here."]), target_key),
        )
        self.db.conn.commit()
        self.db.update_character_vitals(
            room_key=target_key,
            room_vnum=1604,
            room_title="Southern Outer Courtyard",
            room_area="Hobgoblin Keep",
        )
        remote_zone_calls = []

        class RemoteBottleneckLearning:
            def rank_zones_by_xp_per_minute(self, **_kwargs: Any) -> list[dict[str, Any]]:
                return [{"area": "Abandoned City of Calis", "xp_per_min": 999.0}]

            def get_quest_metrics(self) -> dict[str, Any]:
                return {}

            def is_bottleneck_level(self, _level: int) -> bool:
                return True

            def estimate_time_to_level_by_zone(self, _level: int) -> list[dict[str, Any]]:
                remote_zone_calls.append("Abandoned City of Calis")
                return [{"area": "Abandoned City of Calis", "est_time_to_level_sec": 1}]

        local_first_planner = TaskPlanner(
            self.db,
            survival,
            combat,
            skills,
            equipment,
            learning=RemoteBottleneckLearning(),
            mapper=mapper,
            catalogue=catalogue,
            hunting=hunting,
            area_readiness=UnsafeAreaReadiness(),
        )
        local_hunt = local_first_planner.plan_next_task(self.db.get_character_state())
        self.assertEqual(local_hunt.task_type, "hunting", local_hunt)
        self.assertEqual((local_hunt.metadata or {}).get("action"), "pick_and_hunt", local_hunt)
        self.assertIn("orc thief", str((local_hunt.metadata or {}).get("mob_name") or "").lower())
        self.assertEqual(remote_zone_calls, [])

    def test_naked_lv5_outside_hilorex_does_not_stall_hunts_weak_mobs_and_equips_drops(self) -> None:
        # FAKE_MUD_FIXTURE: Lv5 naked Warrior in Hobgoblin Keep (no Hilorex route, no reachable shop)
        r_keep = self.db.upsert_room(1608, "Northern Outer Courtyard - West Wing", "Hobgoblin Keep", description="Orc thieves lurk here.", visited=True)
        self.db.conn.execute(
            "UPDATE rooms SET mobs_seen_json = ? WHERE room_key = ?",
            (json.dumps(["An orc thief is sneaking around here."]), r_keep),
        )
        self.db.update_character_vitals(
            char_name="Stranded",
            class_name="Warrior",
            level=5,
            hp_cur=90,
            hp_max=90,
            resource_type="mana",
            resource_cur=50,
            resource_max=50,
            mv_cur=100,
            mv_max=100,
            gold=0,
            total_copper=0,
            room_key=r_keep,
            room_vnum=1608,
            room_title="Northern Outer Courtyard - West Wing",
            room_area="Hobgoblin Keep",
            practice_points=0,
        )
        # Ensure starter/seeded source drop rule works when orc thief drops a dagger
        async def fake_transport(cmd: str) -> list[str]:
            if cmd == "consider thief":
                return ["The orc thief looks like an easy fight."]
            if cmd == "kill thief":
                self.db.record_kill("orc thief", r_keep, 1608, "Hobgoblin Keep", xp_gained=120, time_to_kill_sec=5.0)
                return [
                    "The orc thief is DEAD!!",
                    "You receive 120 experience points.",
                    "You get a jagged iron dagger from the corpse of an orc thief.",
                ]
            if cmd == "get dagger corpse":
                return ["You get a jagged iron dagger from the corpse of an orc thief."]
            if cmd == "examine dagger":
                return ["It is a jagged iron dagger, a piercing weapon."]
            if cmd == "compare dagger":
                return ["You are not wielding anything."]
            if cmd == "value dagger":
                return ["It seems to be worth 5 gold."]
            if cmd in ("help dagger", "help pierce", "help weapons"):
                return ["Daggers are light piercing weapons usable by warriors."]
            if cmd == "wield dagger":
                return ["You wield a jagged iron dagger."]
            if cmd in ("help sacrifice", "help sac"):
                return ["Syntax: sac <corpse>"]
            if cmd == "sac corpse":
                return ["Hilorex gives you 1 copper coin for your sacrifice."]
            return ["Ok."]

        gate = CommandGate(self.db, fake_transport, clock=self.clock)
        surv = SurvivalPlanner(self.db, gate, clock=self.clock)
        skills = SkillsManager(self.db, gate, surv)
        cat = CatalogueManager(self.db, gate, surv, clock=self.clock)
        eq = EquipmentManager(self.db, gate, surv, catalogue=cat, clock=self.clock)
        mapper = WorldMapper(self.db, gate, clock=self.clock, catalogue=cat)
        boot = BootstrapManager(self.db, gate, mapper, eq, skills, surv, clock=self.clock, report_path=str(self.tmp_dir / "b2.txt"))
        combat = CombatEngine(self.db, gate, surv, cat, clock=self.clock)
        hunting = HuntingManager(self.db, gate, combat=combat, skills=skills)
        planner = TaskPlanner(self.db, surv, combat, skills, eq, mapper=mapper, catalogue=cat, hunting=hunting, bootstrap=boot)
        orch = BotOrchestrator(
            db=self.db,
            gate=gate,
            survival=surv,
            combat=combat,
            skills=skills,
            equipment=eq,
            mapper=mapper,
            catalogue=cat,
            planner=planner,
            bootstrap=boot,
            hunting=hunting,
            clock=self.clock,
        )

        st = self.db.get_character_state()
        self.assertFalse(boot.should_run(st))
        needs_before = planner.assess_needs(st)
        self.assertEqual(needs_before["gear_action"], "none_reachable")
        self.assertEqual(needs_before["recommended_goal"], "leveling")
        self.assertIn("missing_weapon", needs_before["lacks"])

        plan = planner.plan_next_task(st)
        self.assertEqual(plan.task_type, "hunting")
        self.assertEqual(plan.target, "thief")

        orch.start("#botstart")
        res = asyncio.run(orch.step_once())
        self.assertEqual(res["task"], "hunting")
        # Verify orc thief drop was examined, verified via help, and wielded!
        wielded = self.db.get_equipped_gear("wield")
        self.assertEqual(len(wielded), 1)
        self.assertIn("dagger", wielded[0]["item_name"].lower())

        needs_after = planner.assess_needs(self.db.get_character_state())
        self.assertTrue(needs_after["has_weapon"])
        self.assertIn("weapon", needs_after["satisfied"])

    def test_naked_outside_hilorex_prefers_reachable_bag_or_shop_when_verified(self) -> None:
        r_town = self.db.upsert_room(100, "Town Square", "Knat", visited=True)
        self.db.update_character_vitals(
            char_name="Finder",
            class_name="Warrior",
            level=5,
            hp_cur=100,
            hp_max=100,
            gold=50,
            total_copper=5000,
            room_key=r_town,
            room_vnum=100,
            room_area="Knat",
            practice_points=0,
        )
        # Seed >= 10 item_stats rows so data gate passes
        for idx in range(10):
            self.db.upsert_item(
                name=f"dummy armor {idx}",
                keywords=f"armor{idx}",
                item_type="armor",
                wear_location="body",
                stats=[("Armor class", "5")],
                raw_identify_text="Object is armor.",
            )
        # Case 1: Identified usable sword stowed inside a carried bag
        self.db.upsert_item(
            name="a knight longsword",
            keywords="longsword",
            item_type="weapon",
            wear_location="wield",
            level=3,
            stats=[("Damroll", "4"), ("Hitroll", "3")],
            raw_identify_text="Object 'longsword' is weapon. Wear location: wield.",
        )
        self.db.set_kv(
            "carried_bag_contents",
            {"pack": {"bag_name": "a leather backpack", "bag_keyword": "pack", "items": [{"name": "a knight longsword", "keyword": "longsword"}]}},
        )

        gate = CommandGate(self.db, lambda _c: asyncio.sleep(0, result=[]), clock=self.clock)
        surv = SurvivalPlanner(self.db, gate, clock=self.clock)
        skills = SkillsManager(self.db, gate, surv)
        cat = CatalogueManager(self.db, gate, surv, clock=self.clock)
        eq = EquipmentManager(self.db, gate, surv, catalogue=cat, clock=self.clock)
        sup = SuppliesManager(self.db, gate, equipment=eq)
        combat = CombatEngine(self.db, gate, surv, cat, clock=self.clock)
        planner = TaskPlanner(self.db, surv, combat, skills, eq, supplies=sup, catalogue=cat)

        needs_bag = planner.assess_needs(self.db.get_character_state())
        self.assertEqual(needs_bag["gear_action"], "equip_inventory_or_bag")
        self.assertEqual(needs_bag["recommended_goal"], "gear_up")
        task_bag = planner.plan_next_task(self.db.get_character_state())
        self.assertEqual(task_bag.task_type, "equipment")
        self.assertEqual(task_bag.metadata.get("action"), "equip_from_bag")

        # Case 2: No bag item, but reachable affordable shop sells identified sword
        self.db.set_kv("carried_bag_contents", {})
        sh_k = self.db.upsert_shop("Knat Weaponsmith", room_key=r_town, room_vnum=100, area="Knat", raw_list_text="a knight longsword 20 gold")
        self.db.upsert_shop_item(sh_k, "a knight longsword", price=20, currency="gold", level=3, qty_text=None, raw_line="a knight longsword 20 gold")
        needs_shop = planner.assess_needs(self.db.get_character_state())
        self.assertEqual(needs_shop["gear_action"], "buy_shop")
        self.assertEqual(needs_shop["recommended_goal"], "gear_up")
        task_shop = planner.plan_next_task(self.db.get_character_state())
        self.assertEqual(task_shop.task_type, "gear_run")

    def test_already_equipped_lv10_skips_bootstrap_and_lv100_quests(self) -> None:
        r_keep = self.db.upsert_room(1608, "Northern Outer Courtyard - West Wing", "Hobgoblin Keep", visited=True)
        self.db.conn.execute(
            "UPDATE rooms SET mobs_seen_json = ? WHERE room_key = ?",
            (json.dumps(["An orc thief is sneaking around here."]), r_keep),
        )
        self.db.upsert_equipped_gear(slot="wield", item_key="item:sword", item_name="a steel longsword", keyword="sword", score=15.0)
        self.db.upsert_equipped_gear(slot="body", item_key="item:plate", item_name="an iron breastplate", keyword="breastplate", score=12.0)
        self.db.upsert_equipped_gear(slot="legs", item_key="item:legs", item_name="leather leggings", keyword="leggings", score=8.0)

        self.db.update_character_vitals(
            char_name="Veteran",
            class_name="Warrior",
            level=10,
            hp_cur=220,
            hp_max=220,
            resource_type="mana",
            resource_cur=100,
            resource_max=100,
            mv_cur=150,
            mv_max=150,
            room_key=r_keep,
            room_vnum=1608,
            room_title="Northern Outer Courtyard - West Wing",
            room_area="Hobgoblin Keep",
            practice_points=0,
        )

        gate = CommandGate(self.db, lambda _c: asyncio.sleep(0, result=[]), clock=self.clock)
        surv = SurvivalPlanner(self.db, gate, clock=self.clock)
        skills = SkillsManager(self.db, gate, surv)
        cat = CatalogueManager(self.db, gate, surv, clock=self.clock)
        eq = EquipmentManager(self.db, gate, surv, catalogue=cat, clock=self.clock)
        mapper = WorldMapper(self.db, gate, clock=self.clock, catalogue=cat)
        boot = BootstrapManager(self.db, gate, mapper, eq, skills, surv, clock=self.clock, report_path=str(self.tmp_dir / "b3.txt"))
        combat = CombatEngine(self.db, gate, surv, cat, clock=self.clock)
        hunting = HuntingManager(self.db, gate, combat=combat, skills=skills)
        quests = QuestManager(self.db, gate, surv)
        planner = TaskPlanner(self.db, surv, combat, skills, eq, quests=quests, mapper=mapper, catalogue=cat, hunting=hunting, bootstrap=boot)

        st10 = self.db.get_character_state()
        self.assertFalse(boot.should_run(st10))
        needs10 = planner.assess_needs(st10)
        self.assertTrue(needs10["gear_satisfied"])
        self.assertEqual(needs10["gear_action"], "satisfied")
        self.assertEqual(needs10["recommended_goal"], "leveling")
        t10 = planner.plan_next_task(st10)
        self.assertIn(t10.task_type, ("hunting", "travel"))

        # Lv100 with an eligible quest transitions straight to questing
        self.db.upsert_quest_record(
            "Bounty: Keep Champion",
            "Bounty: Keep Champion - slay goblin champion in Hobgoblin Keep",
            source_type="clerk",
            status="in_progress",
            target_mob="goblin champion",
            target_area="Hobgoblin Keep",
            min_level=90,
        )
        self.db.update_character_vitals(level=100)
        st100 = self.db.get_character_state()
        needs100 = planner.assess_needs(st100)
        self.assertTrue(needs100["gear_satisfied"])
        self.assertEqual(needs100["recommended_goal"], "questing")
        t100 = planner.plan_next_task(st100)
        self.assertEqual(t100.task_type, "quest")


if __name__ == "__main__":
    unittest.main()
