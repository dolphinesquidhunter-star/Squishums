import asyncio
import tempfile
import unittest
from pathlib import Path

from dod_bot_pkg.combat import CombatEngine
from dod_bot_pkg.command_gate import CommandGate
from dod_bot_pkg.config import QUEST_PRIORITY_MIN_LEVEL
from dod_bot_pkg.db import BotDatabase
from dod_bot_pkg.equipment import EquipmentManager
from dod_bot_pkg.learning import LearningEngine
from dod_bot_pkg.mapper import WorldMapper, extract_clerk_phrase
from dod_bot_pkg.orchestrator import BotOrchestrator
from dod_bot_pkg.planner import TaskPlanner
from dod_bot_pkg.quests import QuestManager
from dod_bot_pkg.skills import SkillsManager
from dod_bot_pkg.survival import SurvivalPlanner


class FakeClock:
    def __init__(self, t: float = 10000.0) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t

    def advance(self, sec: float) -> None:
        self.t += sec


class TestQuestGiversPart1(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "quest_givers.db"
        self.db = BotDatabase(self.db_path)
        self.clock = FakeClock()

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def test_clerk_phrase_extraction_say_command_and_raw_assignment_stored(self) -> None:
        self.db.upsert_area("Midgaard", "{ 1 10} Diku Midgaard", level_range="1-10", rec_min_level=1, rec_max_level=10)
        self.db.upsert_help_topic(
            "QUESTS",
            0,
            ["QUESTS"],
            "QUESTS",
            body_plain="Syntax: quests\nRepeat the phrase requested by a town quest clerk using say <phrase>.",
        )

        sent: list[str] = []
        raw_assignment = "The quest clerk nods and says, 'Slay Captain Vex within Shadow Keep for 1500 exp and 5 qp.'"

        async def transport(cmd: str) -> list[str]:
            sent.append(cmd)
            if cmd == "look":
                return [
                    "Town Quest Hall",
                    "Banners of the realm hang along the walls.",
                    "A quest clerk is standing here.",
                    "The quest clerk says to you, 'If you seek glory, say \"I seek adventure\" to begin.'",
                    "[Exits: south]",
                ]
            if cmd == "say I seek adventure":
                return [raw_assignment]
            return []

        self.db.update_character_vitals(
            char_name="Alden",
            class_name="Warrior",
            level=85,
            hp_cur=500,
            hp_max=500,
            resource_type="m",
            resource_cur=200,
            resource_max=200,
            room_vnum=3050,
            room_title="Town Quest Hall",
            room_area="Midgaard",
        )

        gate = CommandGate(self.db, transport, clock=self.clock)
        surv = SurvivalPlanner(self.db, gate, clock=self.clock)
        learning = LearningEngine(self.db, clock=self.clock)
        mapper = WorldMapper(self.db, gate, mirror_to_mudlet=False)
        qm = QuestManager(self.db, gate, surv, learning=learning)

        async def _fake_sync() -> None:
            rkey = self.db.upsert_room(3050, "Town Quest Hall", "Midgaard")
            self.db.update_character_vitals(room_key=rkey)
            mapper.current_room_key = rkey
            lines = await transport("look")
            qm.observe_room_for_clerk(rkey, lines, "Midgaard", room_vnum=3050)

        # Verify direct phrase helpers including unquoted sentence after 'say'
        self.assertEqual(
            extract_clerk_phrase("The guild clerk says, 'Please say hail the crown when ready.'"),
            "hail the crown when ready",
        )

        asyncio.run(_fake_sync())
        rk = self.db.get_character_state()["room_key"]
        giver = self.db.get_quest_giver_by_room(rk)
        self.assertIsNotNone(giver)
        self.assertEqual(giver["requested_phrase"], "I seek adventure")
        hubs = self.db.get_quest_hub_rooms()
        self.assertEqual(len(hubs), 1)
        self.assertEqual(hubs[0]["room_key"], rk)

        res = asyncio.run(qm.request_clerk_quest(room_key=rk, mapper=mapper))
        self.assertTrue(res["accepted"])
        self.assertEqual(res["command"], "say I seek adventure")
        self.assertIn("say I seek adventure", sent)

        giver_after = self.db.get_quest_giver_by_room(rk)
        self.assertIsNotNone(giver_after["last_used"])

        stored_quests = self.db.get_quests()
        self.assertEqual(len(stored_quests), 1)
        self.assertEqual(stored_quests[0]["raw_assignment_text"], raw_assignment)
        self.assertEqual(stored_quests[0]["source_type"], "clerk")
        self.assertEqual(stored_quests[0]["target_mob"], "Captain Vex")
        self.assertEqual(stored_quests[0]["target_area"], "Shadow Keep")

    def test_unparseable_clerk_phrase_logs_unknown_and_skips_without_sending(self) -> None:
        self.db.upsert_help_topic("QUESTS", 0, ["QUESTS"], "QUESTS", body_plain="Syntax: quests")
        rk = self.db.upsert_room(3051, "Old Clerk Office", "Midgaard")
        self.db.update_character_vitals(
            char_name="Alden", class_name="Warrior", level=85, hp_cur=200, hp_max=200, room_vnum=3051, room_key=rk
        )

        sent: list[str] = []

        async def transport(cmd: str) -> list[str]:
            sent.append(cmd)
            return []

        gate = CommandGate(self.db, transport, clock=self.clock)
        surv = SurvivalPlanner(self.db, gate, clock=self.clock)
        qm = QuestManager(self.db, gate, surv)

        lines = [
            "Old Clerk Office",
            "A weary quest clerk mutters incoherently behind piles of parchment.",
            "[Exits: north]",
        ]
        info = qm.observe_room_for_clerk(rk, lines, "Midgaard", room_vnum=3051)
        self.assertIsNotNone(info)
        self.assertIsNone(info["requested_phrase"])

        res = asyncio.run(qm.request_clerk_quest(room_key=rk))
        self.assertFalse(res["accepted"])
        self.assertEqual(res["reason"], "unparseable_phrase")
        self.assertEqual(sent, [])

        unk = self.db.conn.execute(
            "SELECT * FROM unknown_lines WHERE context_mode = 'quest_clerk_unparsed_phrase'"
        ).fetchall()
        self.assertGreaterEqual(len(unk), 1)

    def test_safety_guards_block_clerk_quest_acceptance(self) -> None:
        self.db.upsert_help_topic("QUESTS", 0, ["QUESTS"], "QUESTS", body_plain="Syntax: quests")
        rk = self.db.upsert_room(3052, "Clerk Plaza", "Midgaard")
        self.db.upsert_quest_giver(
            room_key=rk,
            mob_name="quest clerk",
            area="Midgaard",
            trigger_text="The quest clerk says, 'Say \"ready\" for a task.'",
            requested_phrase="ready",
        )
        self.db.conn.execute(
            """
            INSERT OR REPLACE INTO alignment_rules (scope_type, scope_name, min_align, max_align, source_help_topic, updated_at)
            VALUES ('class', 'Demon', -1000, -350, 'DEMON', 'now')
            """
        )
        self.db.conn.commit()

        sent: list[str] = []

        async def transport(cmd: str) -> list[str]:
            sent.append(cmd)
            return []

        gate = CommandGate(self.db, transport, clock=self.clock)
        surv = SurvivalPlanner(self.db, gate, clock=self.clock, bp_safety_buffer=15)
        qm = QuestManager(self.db, gate, surv)

        # 1. Corpse timer active
        self.db.update_character_vitals(
            char_name="Malakor", class_name="Demon", level=85, hp_cur=300, hp_max=300,
            resource_type="bp", resource_cur=80, resource_max=100, alignment=-600, room_key=rk, room_vnum=3052
        )
        surv.start_corpse_timer(room_vnum=999, room_key="999::Crypt::Catacombs")
        r1 = asyncio.run(qm.request_clerk_quest(room_key=rk))
        self.assertFalse(r1["accepted"])
        self.assertEqual(r1["reason"], "corpse_recovery_active")
        self.db.set_kv("corpse_recovery", None)

        # 2. Low HP
        self.db.update_character_vitals(hp_cur=90, hp_max=300)
        r2 = asyncio.run(qm.request_clerk_quest(room_key=rk))
        self.assertFalse(r2["accepted"])
        self.assertEqual(r2["reason"], "hp_low")

        # 3. Low BP
        self.db.update_character_vitals(hp_cur=300, hp_max=300, resource_cur=15, resource_max=100)
        r3 = asyncio.run(qm.request_clerk_quest(room_key=rk))
        self.assertFalse(r3["accepted"])
        self.assertEqual(r3["reason"], "bp_low")

        # 4. Alignment out of range
        self.db.update_character_vitals(resource_cur=90, alignment=500)
        r4 = asyncio.run(qm.request_clerk_quest(room_key=rk))
        self.assertFalse(r4["accepted"])
        self.assertTrue(r4["reason"].startswith("alignment_out_of_range"))
        self.assertEqual(sent, [])

    def test_level_80_priority_vs_hunting_hub_routing_and_quest_xphr(self) -> None:
        self.assertEqual(QUEST_PRIORITY_MIN_LEVEL, 80)
        self.db.upsert_area("Midgaard", "{ 1 10} Diku Midgaard", level_range="1-10", rec_min_level=1, rec_max_level=10)
        self.db.upsert_area("Outlands", "{50 90} Elder Outlands", level_range="50-90", rec_min_level=50, rec_max_level=90)
        r_start = self.db.upsert_room(4001, "Market Square", "Midgaard")
        r_hub = self.db.upsert_room(4002, "Quest Clerk Alcove", "Midgaard")
        self.db.upsert_room_exit(r_start, "east", to_room_key=r_hub, to_vnum=4002, verified=True)
        self.db.upsert_room_exit(r_hub, "west", to_room_key=r_start, to_vnum=4001, verified=True)

        self.db.upsert_quest_giver(
            room_key=r_hub,
            mob_name="quest clerk",
            area="Midgaard",
            trigger_text="The quest clerk says, 'Say \"grant quest\" to receive work.'",
            requested_phrase="grant quest",
        )

        self.db.update_character_vitals(
            char_name="Alden",
            class_name="Warrior",
            level=50,
            hp_cur=400,
            hp_max=400,
            resource_type="m",
            resource_cur=150,
            resource_max=150,
            inventory_count=2,
            carrying_max=20,
            weight_cur=20,
            weight_max=200,
            practice_points=0,
            room_vnum=4001,
            room_title="Market Square",
            room_area="Midgaard",
            room_key=r_start,
        )
        self.db.set_kv("active_hunt_target", "shadow boar")

        sent: list[str] = []

        async def transport(cmd: str) -> list[str]:
            sent.append(cmd)
            if cmd == "help quests":
                return ["Syntax: quests"]
            if cmd == "east":
                self.db.update_character_vitals(room_vnum=4002, room_key=r_hub, room_title="Quest Clerk Alcove")
                return [
                    "Quest Clerk Alcove",
                    "A quest clerk stands by a ledger.",
                    "The quest clerk says, 'Say \"grant quest\" to receive work.'",
                    "[Exits: west]",
                ]
            if cmd == "say grant quest":
                return ["The quest clerk says, 'Slay Wraith within Outlands! Reward: 7200 exp and 10 qp.'"]
            return []

        gate = CommandGate(self.db, transport, clock=self.clock)
        surv = SurvivalPlanner(self.db, gate, clock=self.clock)
        combat = CombatEngine(self.db, gate, surv, clock=self.clock)
        skills = SkillsManager(self.db, gate, surv)
        equip = EquipmentManager(self.db, gate, surv)
        learning = LearningEngine(self.db, clock=self.clock)
        mapper = WorldMapper(self.db, gate, mirror_to_mudlet=False)
        mapper.current_room_key = r_start
        qm = QuestManager(self.db, gate, surv, learning=learning)
        planner = TaskPlanner(self.db, surv, combat, skills, equip, quests=qm, learning=learning, mapper=mapper)

        # Add a general (non-starter) quest
        qm.parse_quests_output(["1. Slay Wraith within Outlands"])

        # Below level 80: general quest ranks UNDER routine hunting
        plan_low = planner.plan_next_task(self.db.get_character_state())
        self.assertEqual(plan_low.task_type, "hunting")
        self.assertEqual(plan_low.target, "shadow boar")

        # Below level 80 when passing a clerk safely: accepts clerk quest
        self.db.update_character_vitals(room_vnum=4002, room_key=r_hub, room_title="Quest Clerk Alcove")
        plan_pass_clerk = planner.plan_next_task(self.db.get_character_state())
        self.assertEqual(plan_pass_clerk.task_type, "quest")
        self.assertEqual(plan_pass_clerk.metadata.get("action"), "request_clerk")

        # From level 80: quest tasks outrank routine hunting
        self.db.update_character_vitals(level=80, room_vnum=4001, room_key=r_start, room_title="Market Square")
        plan_80 = planner.plan_next_task(self.db.get_character_state())
        self.assertEqual(plan_80.task_type, "quest")
        self.assertEqual(plan_80.target, "Slay Wraith within Outlands")

        # When no active quests remain at level 80, planner routes to nearest safe quest hub over verified path
        self.db.update_quest_status("Slay Wraith within Outlands", "completed", rewards_text="7200 exp and 10 qp")
        learning.record_quest_completion(
            quest_name="Slay Wraith within Outlands",
            area="Outlands",
            duration_sec=120.0,
            rewards_text="7200 exp and 10 qp",
        )
        qmetrics = learning.get_quest_metrics()
        self.assertEqual(qmetrics["quests_completed"], 1)
        self.assertEqual(qmetrics["total_quest_xp"], 7200)
        self.assertEqual(qmetrics["total_quest_points"], 10)
        self.assertEqual(qmetrics["quest_xp_per_hour"], 216000.0)
        self.assertTrue(qmetrics["quest_beats_hunting"])

        plan_hub = planner.plan_next_task(self.db.get_character_state())
        self.assertEqual(plan_hub.task_type, "quest")
        self.assertEqual(plan_hub.metadata.get("action"), "route_quest_hub")
        self.assertEqual(plan_hub.target, r_hub)
        self.assertGreater(plan_hub.metadata.get("quest_xp_per_hour", 0.0), 0.0)

        # Survival (corpse timer) STILL beats quests even at level 80+
        surv.start_corpse_timer(room_vnum=4001, room_key=r_start)
        self.assertEqual(planner.plan_next_task(self.db.get_character_state()).task_type, "corpse_recovery")
        self.db.set_kv("corpse_recovery", None)

        # Execute route_quest_hub via orchestrator -> steps east and runs say grant quest
        orch = BotOrchestrator(
            db=self.db,
            gate=gate,
            survival=surv,
            combat=combat,
            skills=skills,
            equipment=equip,
            mapper=mapper,
            catalogue=None,
            planner=planner,
            quests=qm,
            learning=learning,
            clock=self.clock,
        )
        orch.start("#botstart")
        step_res = asyncio.run(orch.step_once())
        self.assertTrue(step_res["executed"])
        self.assertEqual(step_res["task"], "quest")
        self.assertIn("east", sent)
        self.assertIn("say grant quest", sent)


if __name__ == "__main__":
    unittest.main()
