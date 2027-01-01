"""Tests for authoritative public quest announcements, lifecycle stages, and turn-in false-completion guards."""
from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path

from dod_bot_pkg.brain import BotBrain
from dod_bot_pkg.command_gate import CommandGate
from dod_bot_pkg.config import BotConfig
from dod_bot_pkg.db import BotDatabase
from dod_bot_pkg.learning import LearningEngine
from dod_bot_pkg.login import LoginState
from dod_bot_pkg.mapper import WorldMapper
from dod_bot_pkg.parser import StreamParser, parse_quest_announcement_line
from dod_bot_pkg.quests import QuestManager
from dod_bot_pkg.survival import SurvivalPlanner


class QuestBroadcastAndTurnInTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmpdir.name) / "quest_test.db"
        self._now = 10_000.0

    def tearDown(self) -> None:
        self.tmpdir.cleanup()

    def _clock(self) -> float:
        self._now += 1.0
        return self._now

    def test_parser_ignores_chat_tells_and_parses_tagged_and_untagged_broadcasts(self) -> None:
        sp = StreamParser()
        # Reject chatter / tells / speech
        for chatter in (
            "Othgar chats: Kaldris has completed the quest 'Slay Yigos' for 500 xp!",
            "Othgar tells you, 'Kaldris has completed the quest!'",
            "Kaldris says 'I completed the quest!'",
            "You say 'Kaldris has completed the quest for 100 exp.'",
            "Mayor Aldric smiles and says, 'Thank you!'",
        ):
            evts = sp.feed_line(chatter)
            self.assertTrue(all(e.kind != "quest_announcement" for e in evts), f"False match for chatter: {chatter!r}")

        # Parse tagged titled broadcast
        d1 = parse_quest_announcement_line(
            "[Quest] Kaldris has completed the quest 'Rats of Myrlith' for 450 exp, 5 glory, and 200 gold!"
        )
        self.assertIsNotNone(d1)
        assert d1 is not None
        self.assertEqual(d1["player_name"], "Kaldris")
        self.assertEqual(d1["quest_title"], "Rats of Myrlith")
        self.assertEqual(d1["xp_gained"], 450)
        self.assertEqual(d1["glory_gained"], 5)
        self.assertEqual(d1["gold_gained"], 200)

        # Parse untagged congratulate broadcast
        d2 = parse_quest_announcement_line(
            "Congratulations to Kaldris on completing the quest 'Missing Parcel' earning 300 xp and 3 glory!"
        )
        self.assertIsNotNone(d2)
        assert d2 is not None
        self.assertEqual(d2["player_name"], "Kaldris")
        self.assertEqual(d2["quest_title"], "Missing Parcel")
        self.assertEqual(d2["xp_gained"], 300)
        self.assertEqual(d2["glory_gained"], 3)

        # Parse untitled broadcast
        d3 = parse_quest_announcement_line("[Quest] Kaldris has completed the quest for 250 xp and 2 glory!")
        self.assertIsNotNone(d3)
        assert d3 is not None
        self.assertEqual(d3["player_name"], "Kaldris")
        self.assertIsNone(d3["quest_title"])
        self.assertEqual(d3["xp_gained"], 250)
        self.assertEqual(d3["glory_gained"], 2)

    def test_brain_handles_broadcast_during_combat_and_capture_and_reconciles_db_persistence(self) -> None:
        brain = BotBrain(
            BotConfig(db_path=str(self.db_path)),
            simulation_isolated=True,
            wall_clock=lambda: 5000.0,
        )
        try:
            brain.db.update_character_vitals(
                char_name="Kaldris",
                class_name="Warrior",
                level=12,
                in_combat=1,
                glory=10,
            )
            brain.login.state = LoginState.LOGGED_IN
            brain.login._logged_in_event.set()
            brain.db.upsert_quest_record(
                "Missing Parcel",
                "Deliver the sealed parcel to Guard Captain in Myrlith.",
                status="in_progress",
                quest_type="deliver_item",
                target_item="sealed parcel",
                target_area="Myrlith",
                quest_stage="item_given",
            )
            # Simulate active query capture (`where`) happening simultaneously
            from dod_bot_pkg.brain import _PendingCapture
            brain._pending_capture = _PendingCapture(command="where", send_ts=1.0)

            # Another player's broadcast must NOT complete our quest
            other_line = "[Quest] Othgar has completed the quest 'Missing Parcel' for 400 xp and 4 glory!"
            brain.on_incoming_line(other_line, other_line)
            self.assertEqual(brain.db.get_quest("Missing Parcel")["status"], "in_progress")
            self.assertEqual(brain.db.get_character_state()["glory"], 10)

            # Our character's broadcast during combat + active capture MUST complete quest idempotently
            our_line = "[Quest] Kaldris has completed the quest 'Missing Parcel' for 400 xp, 4 glory, and 150 gold!"
            brain.on_incoming_line(our_line, our_line)

            q = brain.db.get_quest("Missing Parcel")
            self.assertEqual(q["status"], "completed")
            self.assertEqual(q["quest_stage"], "quest_completed")
            self.assertEqual(q["xp_gained"], 400)
            self.assertEqual(q["gold_gained"], 150)
            self.assertEqual(brain.db.get_character_state()["glory"], 14)

            # Duplicate replay within window + later replay must stay strictly idempotent
            brain.on_incoming_line(our_line, our_line)
            brain.quests.observe_public_quest_announcement(raw_line=our_line, clock_ts=5100.0)
            self.assertEqual(brain.db.get_character_state()["glory"], 14)
            self.assertEqual(len(brain.db.get_quest_completion_logs()), 1)

            anns = brain.db.get_quest_announcements()
            self.assertGreaterEqual(len(anns), 2)
            other_anns = [a for a in anns if a["ambiguity_status"] == "other_player"]
            linked_anns = [a for a in anns if a["linked"] == 1]
            self.assertEqual(len(other_anns), 1)
            self.assertGreaterEqual(len(linked_anns), 1)
            self.assertEqual(linked_anns[0]["matched_quest_name"], "Missing Parcel")
        finally:
            brain.db.close()

        # Verify persistence across DB restart
        reopened = BotDatabase(self.db_path)
        try:
            q_re = reopened.get_quest("Missing Parcel")
            self.assertEqual(q_re["status"], "completed")
            self.assertEqual(q_re["quest_stage"], "quest_completed")
            self.assertEqual(len(reopened.get_quest_completion_logs()), 1)
            self.assertGreaterEqual(len(reopened.get_quest_announcements(linked=True)), 1)
        finally:
            reopened.close()

    def test_untitled_broadcast_requires_unambiguous_single_active_quest(self) -> None:
        db = BotDatabase(self.db_path)
        try:
            db.update_character_vitals(char_name="Kaldris", level=8, glory=0)
            gate = CommandGate(db, lambda _c: [], clock=self._clock)
            qm = QuestManager(db, gate, SurvivalPlanner(db, gate, clock=self._clock), learning=LearningEngine(db, clock=self._clock))

            db.upsert_quest_record("Quest One", "Slay goblin in Outskirts.", status="in_progress")
            db.upsert_quest_record("Quest Two", "Slay rat in Sewers.", status="in_progress")

            res_ambig = qm.observe_public_quest_announcement(
                raw_line="[Quest] Kaldris has completed the quest for 150 xp and 1 glory!",
                clock_ts=100.0,
            )
            self.assertFalse(res_ambig["matched"])
            self.assertEqual(res_ambig["reason"], "ambiguous_multiple_active_quests")
            self.assertEqual(db.get_quest("Quest One")["status"], "in_progress")
            self.assertEqual(db.get_quest("Quest Two")["status"], "in_progress")
            self.assertEqual(db.get_character_state()["glory"], 0)

            # Complete Quest One directly -> now Quest Two is the sole active quest
            db.update_quest_status("Quest One", "completed")
            res_single = qm.observe_public_quest_announcement(
                raw_line="[Quest] Kaldris has completed the quest for 250 xp and 2 glory!",
                clock_ts=200.0,
            )
            self.assertTrue(res_single["matched"])
            self.assertTrue(res_single["completed"])
            self.assertEqual(res_single["quest"], "Quest Two")
            self.assertEqual(db.get_quest("Quest Two")["status"], "completed")
            self.assertEqual(db.get_quest("Quest Two")["quest_stage"], "quest_completed")
            self.assertEqual(db.get_character_state()["glory"], 2)
        finally:
            db.close()

    def test_false_turn_in_completions_blocked_and_give_never_repeated(self) -> None:
        db = BotDatabase(self.db_path)
        try:
            r_sq = db.upsert_room(5001, "Town Square", "Myrlith", "Center.", "north")
            r_npc = db.upsert_room(5002, "Aldric's Hall", "Myrlith", "Aldric is here.", "south")
            db.upsert_room_exit(r_sq, "north", to_room_key=r_npc, to_vnum=5002, verified=True)
            db.upsert_room_exit(r_npc, "south", to_room_key=r_sq, to_vnum=5001, verified=True)
            db.record_mob_spawn("Mayor Aldric", r_npc, 5002, "Myrlith")
            db.update_character_vitals(
                char_name="Kaldris",
                class_name="Mage",
                level=15,
                room_vnum=5002,
                room_title="Aldric's Hall",
                room_area="Myrlith",
                room_key=r_npc,
            )

            sent_cmds: list[str] = []
            qm_replies = {
                "quest complete_false": [
                    "Questmaster says, 'Congratulations on taking the quest! Your reward awaits once you finish!'",
                ],
                "give parcel aldric": [
                    "You give a sealed parcel to Mayor Aldric.",
                    "Mayor Aldric smiles and says, 'Thank you!'",
                ],
                "say secret password": [
                    "Mayor Aldric nods solemnly and smiles, 'Very well, good job.'",
                ],
            }
            mode = {"qm_reply": qm_replies["quest complete_false"]}

            async def transport(cmd: str) -> list[str]:
                sent_cmds.append(cmd)
                if cmd == "help quest":
                    return ["Syntax: quest request, quest info, quest time, quest complete"]
                if cmd == "quest complete":
                    return mode["qm_reply"]
                return qm_replies.get(cmd, ["Ok."])

            gate = CommandGate(db, transport, clock=self._clock)
            surv = SurvivalPlanner(db, gate, clock=self._clock)
            mapper = WorldMapper(db, gate, mirror_to_mudlet=False)
            mapper.current_room_key = r_npc
            qm = QuestManager(db, gate, surv, learning=LearningEngine(db, clock=self._clock))

            # 1. PR #45: complete_questmaster_quest must NOT complete on bare congratulations/reward
            db.upsert_quest_record("Slay Rat", "Slay rat in Sewers", status="in_progress", source_type="questmaster")
            qm_res = asyncio.run(qm.complete_questmaster_quest(quest_name="Slay Rat"))
            self.assertFalse(qm_res["completed"])
            self.assertEqual(db.get_quest("Slay Rat")["status"], "in_progress")

            # Mark Slay Rat complete so active quest set focuses on deliver/speak quests
            db.update_quest_status("Slay Rat", "completed")

            # 2. deliver_item: "You give ..." + "Thank you!" records item_given/npc_acknowledged, does NOT complete, does NOT repeat `give`
            db.upsert_quest_record(
                "Parcel Quest",
                "Deliver the sealed parcel to Mayor Aldric in Myrlith.",
                status="pending",
                quest_type="deliver_item",
                target_item="sealed parcel",
                target_area="Myrlith",
                requirements={"quest_type": "deliver_item", "target_npc": "Mayor Aldric", "requires_turn_in": True},
            )
            r_give1 = asyncio.run(qm.run_quest_step(target_quest="Parcel Quest", mapper=mapper))
            self.assertFalse(r_give1["completed"])
            self.assertTrue(r_give1.get("awaiting_completion"))
            self.assertEqual(r_give1.get("stage"), "item_given")
            q_parcel = db.get_quest("Parcel Quest")
            self.assertEqual(q_parcel["status"], "in_progress")
            self.assertEqual(q_parcel["quest_stage"], "item_given")
            req_parcel = json.loads(q_parcel["requirements_json"])
            self.assertTrue(req_parcel.get("item_given"))
            self.assertTrue(req_parcel.get("npc_acknowledged"))

            # Calling run_quest_step again must NOT repeat `give parcel aldric`!
            give_count_before = sent_cmds.count("give parcel aldric")
            r_give2 = asyncio.run(qm.run_quest_step(target_quest="Parcel Quest", mapper=mapper))
            self.assertFalse(r_give2["completed"])
            self.assertTrue(r_give2.get("awaiting_completion"))
            self.assertEqual(sent_cmds.count("give parcel aldric"), give_count_before)

            # Only authoritative public broadcast finishes Parcel Quest
            ann_fin = qm.observe_public_quest_announcement(
                raw_line="[Quest] Kaldris has completed the quest 'Parcel Quest' for 350 xp and 3 glory!",
                clock_ts=900.0,
            )
            self.assertTrue(ann_fin["completed"])
            self.assertEqual(db.get_quest("Parcel Quest")["status"], "completed")
            self.assertEqual(db.get_quest("Parcel Quest")["quest_stage"], "quest_completed")

            # 3. speak_phrase: "nods / smiles / very well / good job" must NOT falsely mark completed
            db.upsert_quest_record(
                "Password Quest",
                "Speak 'secret password' to Mayor Aldric in Myrlith.",
                status="pending",
                quest_type="speak_phrase",
                target_area="Myrlith",
                requirements={"quest_type": "speak_phrase", "target_npc": "Mayor Aldric", "target_phrase": "secret password"},
            )
            r_sp = asyncio.run(qm.run_quest_step(target_quest="Password Quest", mapper=mapper))
            self.assertFalse(r_sp["completed"])
            self.assertTrue(r_sp.get("awaiting_completion"))
            self.assertEqual(r_sp.get("stage"), "npc_acknowledged")
            self.assertEqual(db.get_quest("Password Quest")["status"], "in_progress")
            self.assertEqual(db.get_quest("Password Quest")["quest_stage"], "npc_acknowledged")
        finally:
            db.close()

    def test_multistep_quest_turnin_never_falls_through_to_combat_or_get(self) -> None:
        db = BotDatabase(self.db_path)
        try:
            r_npc = db.upsert_room(5002, "Aldric's Hall", "Myrlith", "Aldric is here.", "south")
            db.record_mob_spawn("Mayor Aldric", r_npc, 5002, "Myrlith")
            db.record_mob_spawn("Sewer Rat", r_npc, 5002, "Myrlith")
            db.update_character_vitals(
                char_name="Kaldris",
                class_name="Warrior",
                level=15,
                hp_cur=200,
                hp_max=200,
                room_vnum=5002,
                room_title="Aldric's Hall",
                room_area="Myrlith",
                room_key=r_npc,
            )
            sent_cmds: list[str] = []

            async def transport(cmd: str) -> list[str]:
                sent_cmds.append(cmd)
                if cmd == "give tail aldric":
                    return [
                        "You give a rat tail to Mayor Aldric.",
                        "Mayor Aldric smiles and says, 'Thank you!'",
                    ]
                return ["Ok."]

            gate = CommandGate(db, transport, clock=self._clock)
            surv = SurvivalPlanner(db, gate, clock=self._clock)
            mapper = WorldMapper(db, gate, mirror_to_mudlet=False)
            mapper.current_room_key = r_npc
            qm = QuestManager(db, gate, surv, learning=LearningEngine(db, clock=self._clock))

            db.upsert_quest_record(
                "Sewer Menace",
                "Slay the sewer rat and bring the rat tail to Mayor Aldric.",
                status="in_progress",
                quest_type="kill_mob",
                target_mob="sewer rat",
                target_item="rat tail",
                target_area="Myrlith",
                requirements={
                    "quest_type": "kill_mob",
                    "target_mob": "sewer rat",
                    "target_item": "rat tail",
                    "target_npc": "Mayor Aldric",
                    "requires_turn_in": True,
                    "steps": [
                        {"step": "kill", "mob": "sewer rat", "done": True},
                        {"step": "turn_in", "npc": "Mayor Aldric", "item": "rat tail", "done": False},
                    ],
                },
                steps=[
                    {"step": "kill", "mob": "sewer rat", "done": True},
                    {"step": "turn_in", "npc": "Mayor Aldric", "item": "rat tail", "done": False},
                ],
                current_step_index=1,
            )

            res1 = asyncio.run(qm.run_quest_step(target_quest="Sewer Menace", mapper=mapper))
            self.assertFalse(res1["completed"])
            self.assertTrue(res1.get("awaiting_completion"))
            self.assertEqual(res1.get("step"), "turn_in")
            self.assertEqual(res1.get("stage"), "item_given")
            self.assertEqual(db.get_quest("Sewer Menace")["current_step_index"], 2)

            # Second tick must stop cleanly at awaiting_completion and NEVER repeat give, kill, or get!
            sent_before = list(sent_cmds)
            res2 = asyncio.run(qm.run_quest_step(target_quest="Sewer Menace", mapper=mapper))
            self.assertFalse(res2["completed"])
            self.assertTrue(res2.get("awaiting_completion"))
            self.assertEqual(res2.get("reason"), "awaiting_authoritative_completion")
            self.assertEqual(sent_cmds, sent_before)
            self.assertFalse(any(c.startswith(("kill ", "get ")) for c in sent_cmds))

            ann = qm.observe_public_quest_announcement(
                raw_line="[Quest] Kaldris has completed the quest 'Sewer Menace' for 500 xp and 4 glory!",
                clock_ts=1200.0,
            )
            self.assertTrue(ann["completed"])
            self.assertEqual(db.get_quest("Sewer Menace")["status"], "completed")
            self.assertEqual(db.get_quest("Sewer Menace")["quest_stage"], "quest_completed")
        finally:
            db.close()


if __name__ == "__main__":
    unittest.main()
