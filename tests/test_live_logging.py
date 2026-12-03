"""Tests for live structured decision/error-solving logging & Mudlet status mirroring."""

from __future__ import annotations

import asyncio
import logging
import tempfile
import unittest
from pathlib import Path
from typing import Any

from dod_bot_pkg.brain import BotBrain, configure_live_logging
from dod_bot_pkg.combat import CombatEngine
from dod_bot_pkg.command_gate import CommandGate
from dod_bot_pkg.config import BotConfig
from dod_bot_pkg.db import BotDatabase
from dod_bot_pkg.equipment import EquipmentManager
from dod_bot_pkg.orchestrator import BotOrchestrator
from dod_bot_pkg.planner import PlannedTask, TaskPlanner
from dod_bot_pkg.skills import SkillsManager
from dod_bot_pkg.supervisor import ActivePlaySupervisor, LessonFixEngine
from dod_bot_pkg.survival import SurvivalPlanner


class _FakeClock:
    def __init__(self, t: float = 1000.0) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t

    def advance(self, sec: float) -> None:
        self.t += sec


class _DummyMapper:
    async def explore(self, max_steps: int = 1) -> int:
        return 1

    async def step_move(self, direction: str, expected_to_key: str | None = None) -> tuple[bool, str | None]:
        return True, expected_to_key

    async def sync_current_room(self) -> None:
        return None


class _DummyCatalogue:
    async def inspect_mob_consider(self, kw: str, name: str) -> dict[str, Any]:
        return {}


class _ListHandler(logging.Handler):
    def __init__(self) -> None:
        super().__init__(level=logging.INFO)
        self.messages: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.messages.append(record.getMessage())


class TestLiveLoggingAndStatusMirroring(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "live_log_test.db"
        self.db = BotDatabase(self.db_path)
        self.clock = _FakeClock()

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def test_configure_live_logging_creates_console_and_rolling_utf8_file_idempotently(self) -> None:
        log_path = Path(self.tmp.name) / "dod_bot_live.log"
        test_logger = logging.getLogger("dod_test_live_root")
        test_logger.handlers.clear()
        test_logger.propagate = False

        cfg_res = configure_live_logging(
            log_path=log_path,
            max_bytes=2 * 1024 * 1024,
            backup_count=3,
            target_logger=test_logger,
        )
        # Second call must be idempotent (no duplicate handlers)
        configure_live_logging(
            log_path=log_path,
            max_bytes=2 * 1024 * 1024,
            backup_count=3,
            target_logger=test_logger,
        )

        self.assertEqual(len(test_logger.handlers), 2)
        rot_handlers = [
            h for h in test_logger.handlers
            if isinstance(h, logging.handlers.RotatingFileHandler)
        ]
        stream_handlers = [
            h for h in test_logger.handlers
            if isinstance(h, logging.StreamHandler) and not isinstance(h, logging.handlers.RotatingFileHandler)
        ]
        self.assertEqual(len(rot_handlers), 1)
        self.assertEqual(len(stream_handlers), 1)
        self.assertEqual(rot_handlers[0].encoding.lower(), "utf-8")
        self.assertGreaterEqual(rot_handlers[0].maxBytes, 2 * 1024 * 1024)
        self.assertEqual(cfg_res["log_path"], str(log_path))

        test_logger.info("[STATE] Test UTF-8 check: sword — ready")
        for h in test_logger.handlers:
            h.flush()
            h.close()
        test_logger.handlers.clear()

        content = log_path.read_text(encoding="utf-8")
        self.assertIn("[STATE] Test UTF-8 check: sword — ready", content)

        # BotConfig exposes default live_log_path = "dod_bot_live.log"
        self.assertEqual(BotConfig().live_log_path, "dod_bot_live.log")

    def test_orchestrator_emits_structured_think_logs_only_on_change_not_20hz_spam(self) -> None:
        r_town = self.db.upsert_room(1730, "Temple of Hilorex", "Hilorex", visited=True)
        self.db.upsert_room(1731, "Plain Underground Room", "Academy of Hilorex", visited=False)
        self.db.update_character_vitals(
            char_name="Alden",
            class_name="Warrior",
            level=5,
            hp_cur=90,
            hp_max=90,
            resource_type="mana",
            resource_cur=100,
            resource_max=100,
            mv_cur=100,
            mv_max=100,
            room_vnum=1730,
            room_title="Temple of Hilorex",
            room_area="Hilorex",
            room_key=r_town,
            practice_points=0,
        )
        self.db.set_kv("bootstrap_done", True)

        async def fake_transport(cmd: str) -> list[str]:
            return []

        gate = CommandGate(self.db, fake_transport, clock=self.clock)
        surv = SurvivalPlanner(self.db, gate, clock=self.clock)
        skills = SkillsManager(self.db, gate, surv)
        eq = EquipmentManager(self.db, gate, surv)
        combat = CombatEngine(self.db, gate, surv, clock=self.clock)
        lessons = LessonFixEngine(
            self.db, gate, clock=self.clock, fixes_report_path=str(Path(self.tmp.name) / "fixes.txt")
        )
        sup = ActivePlaySupervisor(
            self.db,
            gate,
            survival=surv,
            mapper=_DummyMapper(),
            lesson_engine=lessons,
            clock=self.clock,
        )

        class _StaticPlanner:
            def __init__(self, plan: PlannedTask) -> None:
                self.plan = plan

            def plan_next_task(self, _st: dict[str, Any]) -> PlannedTask:
                return self.plan

        planner = _StaticPlanner(
            PlannedTask(
                task_type="travel",
                category="hunting",
                reason="Explore safe exits",
                target="Hilorex",
                metadata={"action": "explore"},
            )
        )
        orch = BotOrchestrator(
            db=self.db,
            gate=gate,
            survival=surv,
            combat=combat,
            skills=skills,
            equipment=eq,
            mapper=_DummyMapper(),
            catalogue=_DummyCatalogue(),
            planner=planner,
            supervisor=sup,
            clock=self.clock,
        )

        cap = _ListHandler()
        orch_logger = logging.getLogger("dod_orchestrator")
        orch_logger.addHandler(cap)
        prev_level = orch_logger.level
        orch_logger.setLevel(logging.INFO)
        try:
            orch.start("#botstart")
            # Run 5 consecutive ticks with ZERO state/goal/needs changes (simulating 20Hz loop)
            for _ in range(5):
                self.clock.advance(0.05)
                asyncio.run(orch.step_once())

            state_logs = [m for m in cap.messages if m.startswith("[STATE]")]
            needs_logs = [m for m in cap.messages if m.startswith("[NEEDS]")]
            goal_logs = [m for m in cap.messages if m.startswith("[GOAL]")]
            self.assertEqual(len(state_logs), 1, f"Expected 1 [STATE], got {state_logs}")
            self.assertEqual(len(needs_logs), 1, f"Expected 1 [NEEDS], got {needs_logs}")
            self.assertEqual(len(goal_logs), 1, f"Expected 1 [GOAL], got {goal_logs}")
            self.assertIn("Alden", state_logs[0])
            self.assertIn("Lv5", state_logs[0])
            self.assertIn("#1730", state_logs[0])
            self.assertIn("missing_weapon", needs_logs[0])
            self.assertIn("Leveling ->", goal_logs[0])

            # Now mutate state (equip weapon + take damage + change goal + discover mob/item) -> emits updated lines once
            self.db.upsert_equipped_gear(
                slot="wield",
                item_key="item:sword",
                item_name="an iron sword",
                keyword="sword",
                score=12.0,
            )
            self.db.update_character_vitals(hp_cur=80)
            self.db.upsert_mob("a goblin")
            planner.plan = PlannedTask(
                task_type="hunting",
                category="hunting",
                reason="Safe XP/min target",
                target="goblin",
                metadata={"action": "pick_and_hunt"},
            )
            self.clock.advance(0.05)
            asyncio.run(orch.step_once())
            # Repeat unchanged tick again -> must NOT emit extra duplicates
            self.clock.advance(0.05)
            asyncio.run(orch.step_once())

            state_logs2 = [m for m in cap.messages if m.startswith("[STATE]")]
            needs_logs2 = [m for m in cap.messages if m.startswith("[NEEDS]")]
            goal_logs2 = [m for m in cap.messages if m.startswith("[GOAL]")]
            learn_logs2 = [m for m in cap.messages if m.startswith("[LEARN]")]
            self.assertEqual(len(state_logs2), 2)
            self.assertEqual(len(needs_logs2), 2)
            self.assertEqual(len(goal_logs2), 2)
            self.assertGreaterEqual(len(learn_logs2), 1)
            self.assertTrue(any("mobs" in m and "goblin" in m.lower() for m in learn_logs2))
        finally:
            orch_logger.removeHandler(cap)
            orch_logger.setLevel(prev_level)

    def test_fix_and_unknown_learn_logs_deduplicate_and_scrub_secrets(self) -> None:
        cfg = BotConfig(
            db_path=str(self.db_path),
            fixes_report_path=str(Path(self.tmp.name) / "fixes.txt"),
            supervisor_report_path=str(Path(self.tmp.name) / "sup.txt"),
        )
        brain = BotBrain(config=cfg, clock=self.clock)
        cap = _ListHandler()
        for lname in ("dod_brain", "dod_supervisor", "dod_orchestrator"):
            lg = logging.getLogger(lname)
            lg.addHandler(cap)
            lg.setLevel(logging.INFO)
        try:
            brain.kill_switch_active = False
            # Duplicate unknown line fed 3 times -> [LEARN] emitted once for new pattern
            for _ in range(3):
                brain.on_incoming_line(
                    "A shimmering rune pulses overhead.",
                    "A shimmering rune pulses overhead.",
                )
            learn_unknown = [m for m in cap.messages if m.startswith("[LEARN]") and "unknown" in m.lower()]
            self.assertEqual(len(learn_unknown), 1)

            # Repeated identical failure -> [FIX] emitted once without tight-loop spam
            for _ in range(3):
                brain.lesson_engine.apply_fix(
                    "You do not see that here.",
                    context={"keyword_candidates": ["sword", "blade"], "failed_keyword": "sword"},
                )
            fix_logs = [m for m in cap.messages if m.startswith("[FIX]")]
            self.assertEqual(len(fix_logs), 1)
            self.assertIn("try_next_item_keyword", fix_logs[0])

            # Ensure private tell chat (quoted or unquoted) and IPs/secrets are never logged
            brain.on_incoming_line(
                "SomePlayer tells you, 'meet me at 203.0.113.99 password secret'",
                "SomePlayer tells you, 'meet me at 203.0.113.99 password secret'",
            )
            brain.on_incoming_line(
                "SomePlayer tells you unquoted password topsecret at 198.51.100.42",
                "SomePlayer tells you unquoted password topsecret at 198.51.100.42",
            )
            joined = "\n".join(cap.messages)
            self.assertNotIn("203.0.113.99", joined)
            self.assertNotIn("198.51.100.42", joined)
            self.assertNotIn("secret", joined.lower())
        finally:
            for lname in ("dod_brain", "dod_supervisor", "dod_orchestrator"):
                logging.getLogger(lname).removeHandler(cap)
            brain.db.close()

    def test_status_payload_why_payload_and_mudlet_bridge_mirror_decision_needs_fix(self) -> None:
        r_town = self.db.upsert_room(1730, "Temple of Hilorex", "Hilorex", visited=True)
        self.db.update_character_vitals(
            char_name="Alden",
            class_name="Warrior",
            level=3,
            hp_cur=40,
            hp_max=40,
            resource_type="mana",
            resource_cur=100,
            resource_max=100,
            mv_cur=100,
            mv_max=100,
            room_vnum=1730,
            room_title="Temple of Hilorex",
            room_area="Hilorex",
            room_key=r_town,
        )
        self.db.set_kv("bootstrap_done", True)
        gate = CommandGate(self.db, lambda _c: asyncio.sleep(0, result=[]), clock=self.clock)
        surv = SurvivalPlanner(self.db, gate, clock=self.clock)
        skills = SkillsManager(self.db, gate, surv)
        eq = EquipmentManager(self.db, gate, surv)
        combat = CombatEngine(self.db, gate, surv, clock=self.clock)
        lessons = LessonFixEngine(
            self.db, gate, clock=self.clock, fixes_report_path=str(Path(self.tmp.name) / "fixes.txt")
        )
        sup = ActivePlaySupervisor(
            self.db, gate, survival=surv, mapper=_DummyMapper(), lesson_engine=lessons, clock=self.clock
        )
        lessons.apply_fix("Alas, you cannot go that way.", context={"room_key": r_town, "direction": "north"})

        class _StaticPlanner:
            def plan_next_task(self, _st: dict[str, Any]) -> PlannedTask:
                return PlannedTask(
                    task_type="hunting",
                    category="hunting",
                    reason="Safe XP/min target",
                    target="goblin",
                    metadata={"action": "pick_and_hunt"},
                )

        orch = BotOrchestrator(
            db=self.db,
            gate=gate,
            survival=surv,
            combat=combat,
            skills=skills,
            equipment=eq,
            mapper=_DummyMapper(),
            catalogue=_DummyCatalogue(),
            planner=_StaticPlanner(),
            supervisor=sup,
            clock=self.clock,
        )
        orch.start("#botstart")
        asyncio.run(orch.step_once())

        status = orch.build_status_payload()
        self.assertIn("needs_summary", status)
        self.assertIn("last_fix", status)
        self.assertIn("think_summary", status)
        self.assertIn("missing_weapon", status["needs_summary"])
        self.assertIn("mark_exit_blocked_and_reroute", status["last_fix"])
        self.assertIn("Leveling", status["think_summary"])

        why = sup.get_why_payload(10)
        self.assertIn("needs_summary", why)
        self.assertIn("last_fix", why)
        self.assertIn("Needs:", why["summary"])
        self.assertIn("Last fix:", why["summary"])

        lua_text = Path("mudlet/dod_bot_bridge.lua").read_text(encoding="utf-8")
        self.assertIn("needs_summary", lua_text)
        self.assertIn("last_fix", lua_text)
        self.assertIn("NEEDS:", lua_text)
        self.assertIn("LAST FIX:", lua_text)


if __name__ == "__main__":
    unittest.main()
