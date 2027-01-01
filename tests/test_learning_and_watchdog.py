import asyncio
import tempfile
import unittest
from pathlib import Path
from typing import Any

from dod_bot_pkg.combat import CombatEngine
from dod_bot_pkg.command_gate import CommandGate
from dod_bot_pkg.config import ActiveCharacterSession, CharacterCredentials, CharacterProfile
from dod_bot_pkg.db import BotDatabase
from dod_bot_pkg.equipment import EquipmentManager
from dod_bot_pkg.learning import LearningEngine
from dod_bot_pkg.login import LoginManager, LoginState
from dod_bot_pkg.orchestrator import BotOrchestrator
from dod_bot_pkg.planner import TaskPlanner
from dod_bot_pkg.skills import SkillsManager
from dod_bot_pkg.survival import SurvivalPlanner


class FakeClock:
    def __init__(self, t: float = 20000.0) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t

    def advance(self, sec: float) -> None:
        self.t += sec


class DummyMapper:
    async def explore(self, max_steps: int = 1) -> int:
        return 1

    async def step_move(self, direction: str, expected_to_key: str | None = None) -> tuple[bool, str | None]:
        return True, expected_to_key

    async def sync_current_room(self) -> None:
        return None


class DummyCatalogue:
    async def inspect_mob_consider(self, kw: str, name: str) -> dict[str, Any]:
        return {}


class TestLearningAndWatchdog(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = BotDatabase(Path(self.tmp.name) / "learning.db")
        self.clock = FakeClock()

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def test_bad_xp_trend_changes_zone_choice_and_feeds_systems(self) -> None:
        self.db.upsert_area("Midgaard", "{ 1 10} Diku Midgaard", level_range="1-10", rec_min_level=1, rec_max_level=10)
        self.db.upsert_area("Shire", "{ 1 10} Hatchet Shire", level_range="1-10", rec_min_level=1, rec_max_level=10)
        r_mid = self.db.upsert_room(1716, "Temple Square", "Midgaard")
        r_shire = self.db.upsert_room(4001, "Shire Crossroads", "Shire")

        self.db.update_character_vitals(
            char_name="Alden",
            class_name="Warrior",
            level=6,
            hp_cur=140,
            hp_max=140,
            resource_type="m",
            resource_cur=50,
            resource_max=50,
            room_vnum=1716,
            room_title="Temple Square",
            room_area="Midgaard",
            room_key=r_mid,
            practice_points=0,
        )
        self.db.upsert_skill("Warrior", "Skill", 1, "bash", 95)

        # Midgaard: early kills strong, recent kills collapsed + death + waste -> bad negative trend
        for xp, ttk, res_type, waste, result in (
            (1200, 2.0, "m", False, "victory"),
            (1100, 2.0, "m", False, "victory"),
            (20, 15.0, "m", True, "victory"),
            (0, 20.0, "m", True, "death"),
        ):
            acts = ["FAILED:bash goblin(You failed)"] if waste else ["kill goblin"]
            self.db.insert_combat_log(
                mob_name="a goblin",
                room_key=r_mid,
                room_vnum=1716,
                area="Midgaard",
                actions=acts,
                damage_dealt_events=1 if waste else 4,
                damage_taken=50,
                resource_type=res_type,
                resource_used=40 if waste else 0,
                resource_gained=0,
                time_to_kill_sec=ttk,
                rounds=3,
                xp_gained=xp,
                result=result,
            )

        # Shire: consistently high XP/hr and zero deaths
        for _ in range(2):
            self.db.insert_combat_log(
                mob_name="a fat sheep",
                room_key=r_shire,
                room_vnum=4001,
                area="Shire",
                actions=["kill sheep"],
                damage_dealt_events=4,
                damage_taken=5,
                resource_type="m",
                resource_used=0,
                resource_gained=0,
                time_to_kill_sec=2.0,
                rounds=2,
                xp_gained=900,
                result="victory",
            )

        gate = CommandGate(self.db, lambda c: asyncio.sleep(0, result=[]), clock=self.clock)
        surv = SurvivalPlanner(self.db, gate, clock=self.clock)
        combat = CombatEngine(self.db, gate, surv, clock=self.clock)
        skills = SkillsManager(self.db, gate, surv)
        equip = EquipmentManager(self.db, gate, surv)
        le = LearningEngine(
            self.db,
            report_path=Path(self.tmp.name) / "progress_report.txt",
            watchdog_report_path=Path(self.tmp.name) / "watchdog_report.txt",
            clock=self.clock,
        )

        self.db.set_kv("active_hunt_target", "goblin")
        fb = le.feed_into_systems(skills=skills, combat=combat, current_area="Midgaard")
        zc = fb["zone_choice"]
        self.assertTrue(zc.should_switch)
        self.assertEqual(zc.recommended_area, "Shire")
        self.assertIn("Midgaard", zc.scores)
        self.assertGreater(zc.scores["Shire"], zc.scores["Midgaard"])
        self.assertIsNotNone(fb["rotation_head"])
        self.assertEqual(fb["variety_target"], "goblin")
        self.assertGreaterEqual(len(self.db.get_learning_snapshots()), 1)

        planner = TaskPlanner(self.db, surv, combat, skills, equip, learning=le)
        plan = planner.plan_next_task(self.db.get_character_state())
        self.assertEqual(plan.task_type, "travel")
        self.assertEqual(plan.target, "Shire")
        self.assertEqual(plan.metadata.get("action"), "relocate_zone")

    def test_watchdog_reconnect_increasing_backoff_and_stops_after_5_attempts(self) -> None:
        halts: list[str] = []
        sess = ActiveCharacterSession(
            profile=CharacterProfile(profile_id="lyra", name="Lyra"),
            credentials=CharacterCredentials("Lyra", "secretpw"),
            trusted_players=frozenset(),
        )
        gate = CommandGate(self.db, lambda c: asyncio.sleep(0, result=[]), clock=self.clock)
        lm = LoginManager(
            self.db, gate, lambda: sess, on_halt_and_report=halts.append, initially_logged_in=True
        )

        backoffs: list[float] = []
        for expected_attempt in range(1, 6):
            res = lm.on_mud_disconnected("socket_drop")
            self.assertFalse(res["normal_quit"])
            self.assertTrue(res["should_reconnect"])
            self.assertFalse(res["exhausted"])
            self.assertEqual(res["attempt"], expected_attempt)
            backoffs.append(res["backoff_sec"])

        # Backoff strictly increases: 2, 4, 8, 16, 32
        self.assertEqual(backoffs, [2.0, 4.0, 8.0, 16.0, 32.0])
        for i in range(1, len(backoffs)):
            self.assertGreater(backoffs[i], backoffs[i - 1])

        # Attempt 6 (after 5 failures) -> exhausts watchdog, halts, writes report instead of looping
        exhausted = lm.on_mud_disconnected("socket_drop")
        self.assertFalse(exhausted["should_reconnect"])
        self.assertTrue(exhausted["exhausted"])
        self.assertEqual(lm.state, LoginState.ERROR_RECONNECT_EXHAUSTED)
        self.assertTrue(any("max_reconnect_attempts" in h for h in halts))

        watchdog_file = Path(self.tmp.name) / "watchdog_report.txt"
        le = LearningEngine(
            self.db,
            report_path=Path(self.tmp.name) / "progress_report.txt",
            watchdog_report_path=watchdog_file,
            clock=self.clock,
        )
        surv = SurvivalPlanner(self.db, gate, clock=self.clock)
        combat = CombatEngine(self.db, gate, surv, clock=self.clock)
        skills = SkillsManager(self.db, gate, surv)
        equip = EquipmentManager(self.db, gate, surv)
        planner = TaskPlanner(self.db, surv, combat, skills, equip, learning=le)
        orch = BotOrchestrator(
            db=self.db,
            gate=gate,
            survival=surv,
            combat=combat,
            skills=skills,
            equipment=equip,
            mapper=DummyMapper(),
            catalogue=DummyCatalogue(),
            planner=planner,
            learning=le,
            login=lm,
            clock=self.clock,
        )
        orch.start("#botstart")
        step_res = asyncio.run(orch.step_once())
        self.assertFalse(step_res["executed"])
        self.assertTrue(orch.watchdog_paused)
        self.assertEqual(orch.current_task, "WATCHDOG_PAUSED")
        self.assertFalse(orch.running)
        self.assertTrue(watchdog_file.exists())
        self.assertIn("Watchdog Alert Report", watchdog_file.read_text(encoding="utf-8"))

    def test_quit_does_not_reconnect_while_idle_kick_and_hallucinations_handled(self) -> None:
        sent: list[str] = []

        async def transport(cmd: str) -> list[str]:
            sent.append(cmd)
            return []

        sess = ActiveCharacterSession(
            profile=CharacterProfile(profile_id="malakor", name="Malakor", class_name="Demon"),
            credentials=CharacterCredentials("Malakor", "demonpw"),
            trusted_players=frozenset(),
        )
        gate = CommandGate(self.db, transport, clock=self.clock)
        surv = SurvivalPlanner(self.db, gate, clock=self.clock)
        lm = LoginManager(self.db, gate, lambda: sess, initially_logged_in=True)

        # Clean quit -> close does NOT trigger reconnect
        asyncio.run(lm.send_quit())
        disc = lm.on_mud_disconnected()
        self.assertTrue(disc["normal_quit"])
        self.assertFalse(disc["should_reconnect"])
        self.assertEqual(disc["backoff_sec"], 0.0)
        self.assertEqual(lm.state, LoginState.LOGGED_OUT_CLEAN)

        # Hallucination text with alignment IN range -> treated as idle warning & triggers keepalive
        self.db.update_character_vitals(class_name="Demon", alignment=-700, hp_cur=200, hp_max=200)
        self.db.conn.execute(
            """
            INSERT OR REPLACE INTO alignment_rules (scope_type, scope_name, min_align, max_align, source_help_topic, updated_at)
            VALUES ('class', 'Demon', -1000, -350, 'DEMON', 'now')
            """
        )
        self.db.conn.commit()
        combat = CombatEngine(self.db, gate, surv, clock=self.clock)
        skills = SkillsManager(self.db, gate, surv)
        equip = EquipmentManager(self.db, gate, surv)
        planner = TaskPlanner(self.db, surv, combat, skills, equip)
        orch = BotOrchestrator(
            db=self.db,
            gate=gate,
            survival=surv,
            combat=combat,
            skills=skills,
            equipment=equip,
            mapper=DummyMapper(),
            catalogue=DummyCatalogue(),
            planner=planner,
            login=lm,
            clock=self.clock,
        )
        lm.state = LoginState.LOGGED_IN
        info_ok = orch.handle_hallucination_or_idle_text("You see pink elephants dancing before your eyes.")
        self.assertEqual(info_ok["kind"], "idle_warning")
        self.assertTrue(orch.idle_warning_pending)

        orch.start("#botstart")
        asyncio.run(orch.step_once())
        self.assertIn("look", sent)
        self.assertFalse(orch.idle_warning_pending)

        # Hallucination text when alignment is OUT of range -> NOT classified as idle warning
        self.db.update_character_vitals(alignment=400)
        info_bad_align = orch.handle_hallucination_or_idle_text("You see pink elephants dancing before your eyes.")
        self.assertEqual(info_bad_align["kind"], "alignment_hallucination")
        self.assertFalse(info_bad_align["keepalive_needed"])

        # Idle kick -> triggers reconnect & full login sequence
        kick_info = LoginManager.classify_idle_or_hallucination("You disappear into the void.", surv)
        self.assertEqual(kick_info["kind"], "idle_kick")
        self.assertTrue(kick_info["should_reconnect"])

    def test_30_minute_progress_report_written_with_every_field(self) -> None:
        r_mid = self.db.upsert_room(1716, "Temple Square", "Midgaard")
        self.db.update_character_vitals(
            char_name="Lyra",
            class_name="Mage",
            level=18,
            hp_cur=320,
            hp_max=320,
            room_vnum=1716,
            room_area="Midgaard",
            room_key=r_mid,
        )
        self.db.insert_combat_log(
            mob_name="a skeleton",
            room_key=r_mid,
            room_vnum=1716,
            area="Midgaard",
            actions=["cast 'fireball' skeleton"],
            damage_dealt_events=4,
            damage_taken=12,
            resource_type="m",
            resource_used=20,
            resource_gained=0,
            time_to_kill_sec=3.0,
            rounds=2,
            xp_gained=1500,
            result="victory",
        )
        self.db.upsert_character_skill(
            char_name="Lyra",
            class_name="Mage",
            skill_type="Spell",
            skill_name="fireball",
            unlocked_level=12,
            current_pct=90,
            adept_pct=95,
            category="combat",
        )
        self.db.upsert_equipped_gear(
            slot="wield",
            item_key="staff::weapon::15::4",
            item_name="an oak staff",
            keyword="staff",
            score=42.5,
        )

        report_file = Path(self.tmp.name) / "progress_report.txt"
        le = LearningEngine(
            self.db,
            report_path=report_file,
            clock=self.clock,
            report_interval_sec=1800.0,
        )

        # t=0 establishes baseline (not written yet)
        self.assertIsNone(le.maybe_write_progress_report(task="hunting", reason="Hunting skeleton"))
        self.assertFalse(report_file.exists())

        # Advance 10 minutes -> still not due
        self.clock.advance(600.0)
        self.assertIsNone(le.maybe_write_progress_report(task="hunting", reason="Hunting skeleton"))

        # Advance +20 minutes (30 min total) -> writes progress report with all fields
        self.clock.advance(1200.0)
        written = le.maybe_write_progress_report(task="hunting", reason="Hunting skeleton")
        self.assertIsNotNone(written)
        self.assertTrue(report_file.exists())
        text = report_file.read_text(encoding="utf-8")
        for expected in (
            "Level: 18",
            "XP per hour:",
            "Deaths: 0",
            "Current area: Midgaard",
            "Task: hunting",
            "Skills practiced %: 90.0%",
            "Gear score: 42.5",
        ):
            self.assertIn(expected, text)


    def test_level_xp_curve_tracks_latest_remaining_xp(self) -> None:
        # The prompt's xp_cur is lifetime/current XP and xp_needed is remaining XP
        # to the next level. Remaining XP can decrease with kills and increase after
        # an XP penalty, so the level snapshot must track the latest observation.
        self.db.upsert_level_xp_curve(level=64, xp_needed=44513, xp_cur_seen=49237)
        self.db.upsert_level_xp_curve(level=64, xp_needed=43000, xp_cur_seen=50750)
        row = next(r for r in self.db.get_level_xp_curve() if int(r["level"]) == 64)
        self.assertEqual(int(row["xp_needed"]), 43000)
        self.assertEqual(int(row["xp_cur_seen"]), 50750)

        # A later XP loss can increase the remaining amount; the row must follow it.
        self.db.upsert_level_xp_curve(level=64, xp_needed=45000, xp_cur_seen=48750)
        row = next(r for r in self.db.get_level_xp_curve() if int(r["level"]) == 64)
        self.assertEqual(int(row["xp_needed"]), 45000)
        self.assertEqual(int(row["xp_cur_seen"]), 48750)



if __name__ == "__main__":
    unittest.main()
