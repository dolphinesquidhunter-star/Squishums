"""Offline BotBrain + production CommandGate decision-path tests using populated dod_master.db."""
from __future__ import annotations

import asyncio
import json
import shutil
import tempfile
import unittest
from pathlib import Path

from dod_bot_pkg.brain import BotBrain
from dod_bot_pkg.command_gate import FailedActionError
from dod_bot_pkg.config import BotConfig
from dod_bot_pkg.login import LoginState
from dod_bot_pkg.mapper import find_shortest_path
from dod_bot_pkg.replay_sim import FakeClock, SimExit, SimMob, SimRoom, SimulatedMudWorld
from scripts.build_master_db import build_master_database

ROOT_DIR = Path(__file__).resolve().parent.parent
MASTER_DB_PATH = ROOT_DIR / "dod_master.db"


def _copy_or_build_master_db(dst: Path) -> Path:
    if MASTER_DB_PATH.is_file():
        shutil.copy2(MASTER_DB_PATH, dst)
    else:
        build_master_database(output_path=dst, root_dir=ROOT_DIR, backup_existing=False)
    return dst


class RepositoryDecisionIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = _copy_or_build_master_db(Path(self.tmp.name) / "work_master.db")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _make_config(self, **overrides) -> BotConfig:
        base = Path(self.tmp.name)
        defaults = dict(
            db_path=str(self.db_path),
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
            live_log_path=str(base / "dod_bot_live.log"),
        )
        defaults.update(overrides)
        return BotConfig(**defaults)

    def test_mapper_avoids_archive_death_room_without_mutating_rooms_table(self) -> None:
        brain = BotBrain(
            self._make_config(),
            simulation_isolated=True,
            sim_transport_send=lambda _cmd: True,
        )
        try:
            db = brain.db
            r_start = db.upsert_room(99001, "Safe Plaza", "Midgaard", visited=True)
            r_deadly = db.upsert_room(99002, "Deadly Crossroads", "Midgaard", visited=True)
            r_safe = db.upsert_room(99003, "Quiet Lane", "Midgaard", visited=True)
            r_goal = db.upsert_room(99004, "Target Clearing", "Midgaard", visited=True)
            db.upsert_room_exit(r_start, "north", r_deadly, verified=True)
            db.upsert_room_exit(r_deadly, "east", r_goal, verified=True)
            db.upsert_room_exit(r_start, "east", r_safe, verified=True)
            db.upsert_room_exit(r_safe, "north", r_goal, verified=True)

            db.conn.execute(
                """
                INSERT INTO cartobot_repository_records
                    (dataset, record_key, source_path, source_url, record_json, snapshot_id)
                VALUES ('death_rooms', '99002', 'fixture.jsonl', 'fixture://death', ?, 'fixture-snap')
                """,
                (json.dumps({"vnum": 99002, "name": "Deadly Crossroads"}),),
            )
            db.conn.commit()

            direct = find_shortest_path(db, r_start, r_goal)
            penalized = find_shortest_path(
                db, r_start, r_goal, repository_death_room_penalty=100
            )
            self.assertIsNotNone(direct)
            self.assertIsNotNone(penalized)
            self.assertEqual([step[0] for step in penalized], ["east", "north"])
            rm_row = db.get_room(r_deadly)
            self.assertEqual(int(rm_row.get("dangerous") or 0), 0)
        finally:
            brain.db.close()

    def test_hunting_bosses_planner_equipment_quests_and_combat_use_populated_db(self) -> None:
        brain = BotBrain(
            self._make_config(),
            simulation_isolated=True,
            sim_transport_send=lambda _cmd: True,
        )
        try:
            db = brain.db
            room_key = db.upsert_room(99100, "Goblin Outpost", "Hobgoblin Keep", visited=True)
            db.conn.execute(
                """
                INSERT INTO cartobot_repository_records
                    (dataset, record_key, source_path, source_url, record_json, snapshot_id)
                VALUES (?, '99100', 'fixture.jsonl', 'fixture://archive', ?, 'fixture-snap')
                """,
                ("death_rooms", json.dumps({"vnum": 99100, "name": "Goblin Outpost"})),
            )
            db.conn.commit()

            forbidden, room_map = brain.hunting._forbidden_room_keys({"level": 5})
            self.assertNotIn(room_key, forbidden)
            self.assertTrue(room_map[room_key]["archive_death_room"])

            db.update_character_vitals(
                char_name="TestBot",
                class_name="Mage",
                race="Human",
                level=5,
                hp_cur=80,
                hp_max=80,
                resource_type="mana",
                resource_cur=100,
                resource_max=100,
                mv_cur=150,
                mv_max=150,
                room_vnum=99100,
                room_title="Goblin Outpost",
                room_area="Hobgoblin Keep",
                room_key=room_key,
                position="standing",
            )

            danger = brain.bosses.compute_mob_danger("goblin", area="Hobgoblin Keep", room_key=room_key)
            self.assertGreaterEqual(float(danger.danger_score), 0.0)
            self.assertEqual(db.conn.execute("SELECT COUNT(*) FROM mobs").fetchone()[0], 0)

            dctx = brain.planner._build_decision_knowledge_context(db.get_character_state())
            self.assertTrue(dctx["repository_available"])
            self.assertIn("room:cartobot_historical_death_room", dctx["hazards"])
            self.assertIsNotNone(dctx["repository_room_telemetry"])
            self.assertTrue(dctx["repository_context"]["class"])

            item_sources = brain.equipment.get_repository_item_sources("scroll", limit=10)
            self.assertTrue(item_sources)
            self.assertTrue(all(it["equip_eligible"] is False for it in item_sources))
        finally:
            brain.db.close()

    def test_real_offline_botbrain_commands_pass_through_production_command_gate(self) -> None:
        clock = FakeClock()
        world = SimulatedMudWorld(
            seed=42,
            clock=clock,
            initial_char={
                "char_name": "AutonBot",
                "class_name": "Warrior",
                "race": "Human",
                "level": 3,
                "hp_cur": 55,
                "hp_max": 90,
                "mv_cur": 120,
                "mv_max": 120,
                "gold": 500,
                "total_copper": 50000,
                "practice_points": 5,
                "train_points": 2,
                "current_vnum": 1730,
                "position": "standing",
            },
        )
        world.add_room(
            SimRoom(
                vnum=1730,
                title="Midgaard Training Hall",
                area="Newbie School",
                description="A sturdy training hall with exits to the east and north.",
                exits={
                    "east": SimExit(direction="east", to_vnum=1731),
                    "north": SimExit(direction="north", to_vnum=1732),
                },
                mobs=[
                    SimMob(
                        name="a training dummy",
                        keywords=["dummy", "training"],
                        level=2,
                        hp=25,
                        hp_max=25,
                        xp_value=120,
                    )
                ],
            )
        )
        world.add_room(
            SimRoom(
                vnum=1731,
                title="Healer Sanctuary",
                area="Newbie School",
                description="A peaceful sanctuary.",
                exits={"west": SimExit(direction="west", to_vnum=1730)},
                is_no_combat=True,
            )
        )
        world.add_room(
            SimRoom(
                vnum=1732,
                title="Quartermaster Shop",
                area="Newbie School",
                description="Supplies and basic gear are stacked on shelves.",
                exits={"south": SimExit(direction="south", to_vnum=1730)},
                is_no_combat=True,
                mobs=[
                    SimMob(
                        name="Quartermaster",
                        keywords=["quartermaster", "keeper"],
                        level=50,
                        hp=500,
                        hp_max=500,
                        is_shopkeeper=True,
                        shop_inventory=[{"name": "a small lantern", "keywords": "lantern", "cost": 20}],
                    )
                ],
            )
        )

        world.current_vnum = 1730

        brain = BotBrain(
            self._make_config(
                non_combat_min_delay=0.0,
                non_combat_max_delay=0.0,
            ),
            require_populated_knowledge=True,
            clock=clock,
            wall_clock=clock,
            simulation_isolated=True,
            sim_transport_send=world.transport_send,
        )
        try:
            world.bind_brain(brain)
            brain.login.state = LoginState.LOGGED_IN
            brain.login._logged_in_event.set()
            brain.kill_switch_active = False
            brain.orchestrator.start("#botstart_sim")

            readiness = brain.check_runtime_knowledge_readiness()
            self.assertEqual(readiness["status"], "ready")
            self.assertTrue(readiness["ready"])

            quest_guidance = brain.quests.get_documented_quest_guidance("Hobgoblin Keep", player_level=3)
            self.assertTrue(quest_guidance["repository_matches"])

            combat_guidance = brain.combat.get_documented_combat_guidance("goblin", ["kill", "bash"])
            self.assertIn("repository_mob_prior", combat_guidance)

            async def _exercise_gate() -> None:
                res_look = await brain.gate.send("look", cooldown_key="test:look", respect_cooldown=False)
                self.assertEqual(res_look.outcome, "ok")

                res_move = await brain.gate.send("east", cooldown_key="test:move:east", respect_cooldown=False)
                self.assertEqual(res_move.outcome, "ok")
                self.assertEqual(world.current_vnum, 1731)

                res_back = await brain.gate.send("west", cooldown_key="test:move:west", respect_cooldown=False)
                self.assertEqual(res_back.outcome, "ok")
                self.assertEqual(world.current_vnum, 1730)

                res_kill = await brain.gate.send("kill dummy", cooldown_key="test:kill", respect_cooldown=False)
                self.assertEqual(res_kill.outcome, "ok")

                res_rest = await brain.gate.send("rest", cooldown_key="test:rest", respect_cooldown=False)
                self.assertEqual(res_rest.outcome, "ok")

                res_stand = await brain.gate.send("stand", cooldown_key="test:stand", respect_cooldown=False)
                self.assertEqual(res_stand.outcome, "ok")

                res_shop_mv = await brain.gate.send("north", cooldown_key="test:move:north", respect_cooldown=False)
                self.assertEqual(res_shop_mv.outcome, "ok")
                self.assertEqual(world.current_vnum, 1732)

                res_list = await brain.gate.send("list", cooldown_key="test:list", respect_cooldown=False)
                self.assertEqual(res_list.outcome, "ok")

                cmd_count = brain.db.conn.execute("SELECT COUNT(*) FROM command_log").fetchone()[0]
                self.assertGreaterEqual(cmd_count, 8)

                # Kill switch halts CommandGate immediately on #botstop
                brain.kill_switch_active = True
                with self.assertRaises(FailedActionError):
                    await brain.gate.send("south", cooldown_key="test:blocked", respect_cooldown=False)
                self.assertEqual(world.current_vnum, 1732)

            asyncio.run(_exercise_gate())
        finally:
            brain.db.close()


if __name__ == "__main__":
    unittest.main()
