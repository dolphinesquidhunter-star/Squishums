import asyncio
import json
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any

from dod_bot_pkg.brain import BotBrain
from dod_bot_pkg.combat import CombatEngine
from dod_bot_pkg.command_gate import CommandGate
from dod_bot_pkg.config import (
    ActiveCharacterSession,
    BotConfig,
    CharacterCredentials,
    CharacterProfile,
)
from dod_bot_pkg.db import BotDatabase
from dod_bot_pkg.equipment import EquipmentManager
from dod_bot_pkg.login import LoginManager, LoginState
from dod_bot_pkg.orchestrator import BotOrchestrator
from dod_bot_pkg.planner import PlannedTask, TaskPlanner
from dod_bot_pkg.skills import SkillsManager
from dod_bot_pkg.survival import SurvivalPlanner


class FakeClock:
    def __init__(self, t: float = 5000.0) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t

    def advance(self, sec: float) -> None:
        self.t += sec


class FakeSurvival:
    def __init__(self, *, corpse_rem: float | None = None, bp_low: bool = False) -> None:
        self.corpse_rem = corpse_rem
        self.bp_low = bp_low
        self.calls: list[str] = []

    def corpse_time_remaining(self) -> float | None:
        return self.corpse_rem

    async def recover_corpse(self, death_room_key: str, recall_room_key: str, mapper: Any = None) -> dict[str, Any]:
        self.calls.append(f"recover_corpse:{death_room_key}")
        self.corpse_rem = None
        return {"recovered": True}

    def needs_early_bp_refill(self) -> bool:
        return self.bp_low

    async def refill_bp_early(self, target_mob: str | None = None) -> dict[str, Any]:
        self.calls.append("refill_bp_early")
        self.bp_low = False
        return {"ok": True}

    async def satisfy_hunger(self) -> Any:
        self.calls.append("satisfy_hunger")
        return type("Res", (), {"satisfied": True})()

    async def satisfy_thirst(self) -> Any:
        self.calls.append("satisfy_thirst")
        return type("Res", (), {"satisfied": True})()


class FakeCombat:
    def __init__(self) -> None:
        self.hunger_pending = False
        self.thirst_pending = False
        self.calls: list[str] = []

    async def run_combat_step(self, target_keyword: str, actions: Any) -> dict[str, Any]:
        self.calls.append(f"combat:{target_keyword}")
        return {"ok": True}

    async def run_variety_cycle(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append("variety_cycle")
        return {"ok": True}


class FakeSkills:
    def __init__(self) -> None:
        self.calls: list[str] = []

    async def train_unlocked_skills(self, mapper: Any = None) -> dict[str, Any]:
        self.calls.append("train")
        return {"trained": []}

    def build_combat_rotation(self) -> list[Any]:
        return []


class FakeEquipment:
    def __init__(self) -> None:
        self.calls: list[str] = []

    async def manage_carry_and_weight(self, mapper: Any = None) -> dict[str, Any]:
        self.calls.append("manage_carry")
        return {"ok": True}

    async def identify_item(self, item_keyword: str) -> dict[str, Any]:
        self.calls.append(f"identify:{item_keyword}")
        return {"ok": True}

    def refresh_want_list(self) -> list[Any]:
        self.calls.append("refresh_want_list")
        return []

    async def run_starter_chest_step(self) -> dict[str, Any]:
        self.calls.append("starter_chest")
        return {"ok": True, "items_taken": ["starter sword"]}

    async def run_starter_smithy_step(self) -> dict[str, Any]:
        self.calls.append("starter_smithy")
        return {"sent": True, "wielded": False}


class FakeMapper:
    def __init__(self) -> None:
        self.calls: list[str] = []

    async def sync_current_room(self, current_area: str | None = None) -> dict[str, Any]:
        self.calls.append("sync_current_room")
        return {"synced": True}

    async def explore(self, max_steps: int = 1) -> int:
        self.calls.append(f"explore:{max_steps}")
        return 1

    async def step_move(self, direction: str, expected_to_key: str | None = None) -> tuple[bool, str]:
        self.calls.append(f"step_move:{direction}")
        return True, "verified"


class FakeCatalogue:
    def __init__(self) -> None:
        self.calls: list[str] = []

    async def inspect_mob_consider(self, mob_keyword: str, mob_name: str) -> dict[str, Any]:
        self.calls.append(f"consider:{mob_keyword}")
        return {"ok": True}


class FakePlanner:
    def __init__(self, tasks: list[PlannedTask]) -> None:
        self._tasks = list(tasks)
        self.calls = 0

    def plan_next_task(self, player_state: dict[str, Any]) -> PlannedTask:
        self.calls += 1
        if self._tasks:
            return self._tasks.pop(0)
        return PlannedTask(task_type="hunting", category="hunting", reason="Hunt", target="rat")


class TestOrchestratorAndLogin(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.clock = FakeClock()
        self.db = BotDatabase(Path(self.tmp.name) / "orch.db")

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def test_low_level_starter_room_actions_override_non_survival_plan(self) -> None:
        self.db.upsert_room(1731, "Underground Hideout", "Hobgoblin Keep")
        self.db.update_character_vitals(
            char_name="Testi",
            level=2,
            class_name="Angel",
            room_vnum=1731,
            room_area="Hobgoblin Keep",
            hp_cur=38,
            hp_max=38,
            resource_cur=106,
            resource_max=106,
            mv_cur=110,
            mv_max=110,
        )
        self.db.set_kv("starter_chest_empty_verified", False)
        sent: list[str] = []

        async def transport(cmd: str) -> list[str]:
            sent.append(cmd)
            return []

        gate = CommandGate(self.db, transport, clock=self.clock)
        fake_surv = FakeSurvival()
        fake_comb = FakeCombat()
        fake_sk = FakeSkills()
        fake_eq = FakeEquipment()
        fake_map = FakeMapper()
        fake_cat = FakeCatalogue()
        fake_plan = FakePlanner([PlannedTask(task_type="hunting", category="hunting", reason="Hunt", target="rat")])
        orch = BotOrchestrator(
            db=self.db,
            gate=gate,
            survival=fake_surv,
            combat=fake_comb,
            skills=fake_sk,
            equipment=fake_eq,
            mapper=fake_map,
            catalogue=fake_cat,
            planner=fake_plan,
            clock=self.clock,
        )
        orch.start("#botstart")

        result = asyncio.run(orch.step_once())

        self.assertEqual(result["task"], "starter_chest")
        self.assertEqual(fake_eq.calls, ["starter_chest"])
        self.assertEqual(fake_plan.calls, 1)

    def test_renewable_chest_processed_flag_unlocks_smithy_without_empty_observation(self) -> None:
        self.db.upsert_room(1732, "Gurg's Smithy", "Academy of Hilorex")
        self.db.update_character_vitals(
            char_name="Testi",
            level=2,
            class_name="Angel",
            room_vnum=1732,
            room_area="Academy of Hilorex",
            hp_cur=38,
            hp_max=38,
            resource_cur=106,
            resource_max=106,
            mv_cur=110,
            mv_max=110,
        )
        # The real starter chest always has stock; processed must advance even
        # though no empty-container observation can ever be true.
        self.db.set_kv("starter_chest_processed", True)
        self.db.set_kv("starter_chest_empty_verified", False)
        gate = CommandGate(self.db, lambda cmd: asyncio.sleep(0, result=[]), clock=self.clock)
        fake_eq = FakeEquipment()
        orch = BotOrchestrator(
            db=self.db,
            gate=gate,
            survival=FakeSurvival(),
            combat=FakeCombat(),
            skills=FakeSkills(),
            equipment=fake_eq,
            mapper=FakeMapper(),
            catalogue=FakeCatalogue(),
            planner=FakePlanner([PlannedTask(task_type="hunting", category="hunting", reason="Hunt", target="rat")]),
            clock=self.clock,
        )
        orch.start("#botstart")

        result = asyncio.run(orch.step_once())

        self.assertEqual(result["task"], "starter_smithy")
        self.assertEqual(fake_eq.calls, ["starter_smithy"])

    def test_low_level_planner_routes_to_starter_chest_from_known_room_graph(self) -> None:
        start_key = self.db.upsert_room(1730, "Magical Room", "Hobgoblin Keep")
        chest_key = self.db.upsert_room(1731, "Underground Hideout", "Hobgoblin Keep")
        self.db.upsert_room_exit(
            start_key,
            "northeast",
            to_room_key=chest_key,
            verified=True,
            provenance="live_observation",
        )
        self.db.update_character_vitals(
            char_name="Testi",
            level=2,
            class_name="Angel",
            room_vnum=1730,
            room_area="Hobgoblin Keep",
            room_key=start_key,
            hp_cur=38,
            hp_max=38,
            resource_cur=106,
            resource_max=106,
            mv_cur=110,
            mv_max=110,
            practice_points=0,
        )
        self.db.set_kv("starter_chest_empty_verified", False)

        async def transport(cmd: str) -> list[str]:
            return []

        gate = CommandGate(self.db, transport, clock=self.clock)
        surv = SurvivalPlanner(self.db, gate, clock=self.clock)
        combat = CombatEngine(self.db, gate, surv, clock=self.clock)
        skills = SkillsManager(self.db, gate, surv)
        equipment = EquipmentManager(self.db, gate, surv)
        planner = TaskPlanner(
            self.db,
            surv,
            combat,
            skills,
            equipment,
            mapper=FakeMapper(),
        )

        plan = planner.plan_next_task(self.db.get_character_state())

        self.assertEqual(plan.task_type, "travel")
        self.assertEqual(plan.target, chest_key)
        self.assertEqual(plan.metadata.get("action"), "starter_gear")
        self.assertEqual(plan.metadata.get("starter_goal"), "starter chest")
        self.assertEqual(plan.metadata.get("path"), [("northeast", chest_key)])

    def test_orchestrator_executes_starter_gear_travel_path(self) -> None:
        start_key = self.db.upsert_room(1730, "Magical Room", "Hobgoblin Keep")
        chest_key = self.db.upsert_room(1731, "Underground Hideout", "Hobgoblin Keep")
        self.db.upsert_room_exit(start_key, "northeast", to_room_key=chest_key, verified=True)
        self.db.update_character_vitals(
            char_name="Testi",
            level=2,
            class_name="Angel",
            room_vnum=1730,
            room_area="Hobgoblin Keep",
            room_key=start_key,
            hp_cur=38,
            hp_max=38,
            resource_cur=106,
            resource_max=106,
            mv_cur=110,
            mv_max=110,
        )
        sent: list[str] = []

        async def transport(cmd: str) -> list[str]:
            sent.append(cmd)
            return []

        gate = CommandGate(self.db, transport, clock=self.clock)
        fake_map = FakeMapper()
        fake_plan = FakePlanner(
            [
                PlannedTask(
                    task_type="travel",
                    category="equipment",
                    reason="Starter gear bootstrap",
                    target=chest_key,
                    metadata={
                        "action": "starter_gear",
                        "dest": {"room_key": chest_key, "path": [("northeast", chest_key)]},
                        "path": [("northeast", chest_key)],
                    },
                )
            ]
        )
        orch = BotOrchestrator(
            db=self.db,
            gate=gate,
            survival=FakeSurvival(),
            combat=FakeCombat(),
            skills=FakeSkills(),
            equipment=FakeEquipment(),
            mapper=fake_map,
            catalogue=FakeCatalogue(),
            planner=fake_plan,
            clock=self.clock,
        )
        orch.start("#botstart")

        result = asyncio.run(orch.step_once())

        self.assertEqual(result["task"], "travel")
        self.assertIn("step_move:northeast", fake_map.calls)

    def test_planner_and_orchestrator_priority_survival_before_hunting(self) -> None:
        # Both active hunt target AND survival corpse/bp/hunger exist -> survival must win
        self.db.upsert_room(1716, "Temple Square", "Midgaard")
        self.db.update_character_vitals(
            char_name="Moradin",
            race="Demon",
            class_name="Demon",
            level=15,
            hp_cur=150,
            hp_max=200,
            resource_type="bp",
            resource_cur=18,
            resource_max=100,
            mv_cur=200,
            mv_max=200,
            room_vnum=1716,
            room_area="Midgaard",
            room_key="1716::Temple Square::Midgaard",
            xp_cur=1000,
            practice_points=3,
        )
        self.db.set_kv("active_hunt_target", "goblin")
        self.db.upsert_skill("Demon", "Spell", 10, "hellfire", 95)

        sent: list[str] = []

        async def transport(cmd: str) -> list[str]:
            sent.append(cmd)
            return []

        gate = CommandGate(self.db, transport, clock=self.clock)
        surv = SurvivalPlanner(self.db, gate, clock=self.clock, bp_safety_buffer=15)
        combat = CombatEngine(self.db, gate, surv, clock=self.clock)
        skills = SkillsManager(self.db, gate, surv)
        equip = EquipmentManager(self.db, gate, surv)
        planner = TaskPlanner(self.db, surv, combat, skills, equip)

        # Corpse active -> survival corpse_recovery first
        surv.start_corpse_timer(room_vnum=1720, room_key="1720::Dark Alley::Midgaard")
        t1 = planner.plan_next_task(self.db.get_character_state())
        self.assertEqual(t1.task_type, "corpse_recovery")
        self.assertEqual(t1.category, "survival")

        # Clear corpse, set bp low -> bp_refill before training/equipment/hunting
        self.db.set_kv("corpse_recovery", None)
        t2 = planner.plan_next_task(self.db.get_character_state())
        self.assertEqual(t2.task_type, "bp_refill")
        self.assertEqual(t2.category, "survival")

        # Restore bp, set hunger -> hunger before training/hunting
        self.db.update_character_vitals(resource_cur=80)
        combat.hunger_pending = True
        t3 = planner.plan_next_task(self.db.get_character_state())
        self.assertEqual(t3.task_type, "hunger")
        self.assertEqual(t3.category, "survival")

        # Clear hunger -> training before hunting
        combat.hunger_pending = False
        t4 = planner.plan_next_task(self.db.get_character_state())
        self.assertEqual(t4.task_type, "training")

        # Now test BotOrchestrator wiring with fake modules
        fake_surv = FakeSurvival(corpse_rem=850.0)
        fake_comb = FakeCombat()
        fake_sk = FakeSkills()
        fake_eq = FakeEquipment()
        fake_map = FakeMapper()
        fake_cat = FakeCatalogue()
        fake_plan = FakePlanner(
            [
                PlannedTask(
                    task_type="corpse_recovery",
                    category="survival",
                    reason="Corpse timer active",
                    target="1720::Dark Alley::Midgaard",
                ),
                PlannedTask(
                    task_type="hunting",
                    category="hunting",
                    reason="Hunt goblin",
                    target="goblin",
                ),
            ]
        )
        orch = BotOrchestrator(
            db=self.db,
            gate=gate,
            survival=fake_surv,
            combat=fake_comb,
            skills=fake_sk,
            equipment=fake_eq,
            mapper=fake_map,
            catalogue=fake_cat,
            planner=fake_plan,
            clock=self.clock,
        )
        orch.start("#botstart")
        r1 = asyncio.run(orch.step_once())
        self.assertEqual(r1["task"], "corpse_recovery")
        self.assertEqual(fake_surv.calls, ["recover_corpse:1720::Dark Alley::Midgaard"])
        self.assertEqual(fake_comb.calls, [])

        r2 = asyncio.run(orch.step_once())
        self.assertEqual(r2["task"], "hunting")
        self.assertEqual(fake_comb.calls, ["combat:goblin"])

    def test_botstop_halts_within_one_second_and_sends_nothing_while_stopped(self) -> None:
        sent: list[str] = []
        emitted: list[dict[str, Any]] = []

        async def transport(cmd: str) -> list[str]:
            sent.append(cmd)
            return []

        async def emit_status(payload: dict[str, Any]) -> None:
            emitted.append(payload)

        class CombatCallingGate:
            hunger_pending = False
            thirst_pending = False

            async def run_combat_step(self, target_keyword: str, actions: Any) -> dict[str, Any]:
                await gate.send(f"kill {target_keyword}", cooldown_key=f"kill:{len(sent)}")
                self.clock_ref.advance(1.0)
                return {"ok": True}

        stopped_flag = False
        gate = CommandGate(self.db, transport, is_stopped=lambda: stopped_flag, clock=self.clock)
        self.db.update_character_vitals(hp_cur=100, hp_max=100, room_vnum=1716, xp_cur=100)
        combat = CombatCallingGate()
        combat.clock_ref = self.clock

        fake_plan = FakePlanner([])
        orch = BotOrchestrator(
            db=self.db,
            gate=gate,
            survival=FakeSurvival(),
            combat=combat,
            skills=FakeSkills(),
            equipment=FakeEquipment(),
            mapper=FakeMapper(),
            catalogue=FakeCatalogue(),
            planner=fake_plan,
            emit_status=emit_status,
            is_stopped=lambda: stopped_flag,
            clock=self.clock,
            loop_tick_sec=0.05,
        )

        async def scenario() -> float:
            nonlocal stopped_flag
            orch.start("#botstart")
            orch._loop_task = asyncio.create_task(orch.run_loop())
            await asyncio.sleep(0.06)
            t0 = time.monotonic()
            stopped_flag = True
            await orch.stop_and_wait("#botstop", timeout=0.8)
            elapsed = time.monotonic() - t0
            count_at_stop = len(sent)
            await asyncio.sleep(0.12)
            self.assertEqual(len(sent), count_at_stop)
            return elapsed

        elapsed = asyncio.run(scenario())
        self.assertLess(elapsed, 1.0)
        self.assertTrue(orch.is_stopped())
        self.assertTrue(emitted[-1]["kill_switch"])
        self.assertEqual(emitted[-1]["state"], "STOPPED")
        self.assertIn("KILL SWITCH", emitted[-1]["banner"])

    def test_stuck_detection_5_minutes_triggers_recovery_and_pauses(self) -> None:
        sent: list[str] = []
        emitted: list[dict[str, Any]] = []

        async def transport(cmd: str) -> list[str]:
            sent.append(cmd)
            return ["Temple Square", "[Exits: north south]"]

        async def emit_status(payload: dict[str, Any]) -> None:
            emitted.append(payload)

        gate = CommandGate(self.db, transport, clock=self.clock)
        mapper = FakeMapper()
        self.db.update_character_vitals(
            hp_cur=200,
            hp_max=200,
            room_vnum=1716,
            room_key="1716::Temple Square::Midgaard",
            xp_cur=5000,
        )
        orch = BotOrchestrator(
            db=self.db,
            gate=gate,
            survival=FakeSurvival(),
            combat=FakeCombat(),
            skills=FakeSkills(),
            equipment=FakeEquipment(),
            mapper=mapper,
            catalogue=FakeCatalogue(),
            planner=FakePlanner([]),
            emit_status=emit_status,
            clock=self.clock,
            stuck_timeout_sec=300.0,
        )

        orch.start("#botstart")
        # First step establishes baseline at t=5000
        res1 = asyncio.run(orch.step_once())
        self.assertEqual(res1["task"], "hunting")

        # Advance 301 seconds with NO xp, room, or hp change
        self.clock.advance(301.0)
        res2 = asyncio.run(orch.step_once())
        self.assertTrue(res2.get("stuck"))
        self.assertEqual(res2["task"], "PAUSED_STUCK")
        self.assertIn("look", sent)
        self.assertIn("recall", sent)
        self.assertIn("sync_current_room", mapper.calls)
        self.assertTrue(orch.paused_stuck)
        self.assertFalse(orch.running)

        # Calling step_once again must NOT loop blindly while paused
        sent_before = len(sent)
        res3 = asyncio.run(orch.step_once())
        self.assertFalse(res3["executed"])
        self.assertEqual(len(sent), sent_before)
        self.assertEqual(emitted[-1]["task"], "PAUSED_STUCK")

    def test_status_payload_has_all_required_fields_and_red_banner(self) -> None:
        self.db.upsert_area(
            "Midgaard",
            "{ 1 30} Diku    Midgaard",
            level_range="1-30",
            rec_min_level=1,
            rec_max_level=30,
        )
        self.db.upsert_room(1716, "Temple Square", "Midgaard")
        self.db.update_character_vitals(
            char_name="Lyra",
            hp_cur=145,
            hp_max=200,
            resource_type="m",
            resource_cur=90,
            resource_max=150,
            mv_cur=210,
            mv_max=220,
            room_vnum=1716,
            room_area="Midgaard",
            room_key="1716::Temple Square::Midgaard",
            xp_cur=2000,
        )
        self.db.insert_combat_log(
            mob_name="a bog rat",
            room_key="1716::Temple Square::Midgaard",
            room_vnum=1716,
            area="Midgaard",
            actions=["kill rat"],
            damage_dealt_events=3,
            damage_taken=5,
            resource_type="m",
            resource_used=0,
            resource_gained=0,
            time_to_kill_sec=2.0,
            rounds=2,
            xp_gained=1200,
            result="victory",
        )
        self.db.insert_combat_log(
            mob_name="a dragon",
            room_key="1716::Temple Square::Midgaard",
            room_vnum=1716,
            area="Midgaard",
            actions=["kill dragon"],
            damage_dealt_events=0,
            damage_taken=200,
            resource_type="m",
            resource_used=0,
            resource_gained=0,
            time_to_kill_sec=1.0,
            rounds=1,
            xp_gained=0,
            result="death",
        )
        self.db.log_command_outcome("kill rat", (1716, 145, 90, 2, ""), "ok")
        self.db.log_unknown_line("Weird mud line", "Weird mud line", "normal", 1716, False)

        gate = CommandGate(self.db, lambda c: asyncio.sleep(0, result=[]), clock=self.clock)
        orch = BotOrchestrator(
            db=self.db,
            gate=gate,
            survival=FakeSurvival(),
            combat=FakeCombat(),
            skills=FakeSkills(),
            equipment=FakeEquipment(),
            mapper=FakeMapper(),
            catalogue=FakeCatalogue(),
            planner=FakePlanner([]),
            clock=self.clock,
        )

        # Initially stopped -> kill switch banner present
        st_stopped = orch.build_status_payload()
        for key in (
            "state",
            "kill_switch",
            "banner",
            "task",
            "reason",
            "hp_cur",
            "hp_max",
            "resource_cur",
            "resource_max",
            "resource_type",
            "mv_cur",
            "mv_max",
            "area",
            "rec_level_range",
            "xp_per_hour",
            "deaths",
            "last_command",
            "unknown_lines_count",
        ):
            self.assertIn(key, st_stopped)
        self.assertEqual(st_stopped["state"], "STOPPED")
        self.assertTrue(st_stopped["kill_switch"])
        self.assertEqual(st_stopped["banner"], "KILL SWITCH ENGAGED")
        self.assertEqual(st_stopped["area"], "Midgaard")
        self.assertEqual(st_stopped["rec_level_range"], "1-30")
        self.assertGreater(st_stopped["xp_per_hour"], 0)
        self.assertEqual(st_stopped["deaths"], 1)
        self.assertEqual(st_stopped["last_command"], "kill rat")
        self.assertEqual(st_stopped["unknown_lines_count"], 1)

        # Running -> banner cleared
        orch.start("#botstart")
        st_running = orch.build_status_payload()
        self.assertEqual(st_running["state"], "RUNNING")
        self.assertFalse(st_running["kill_switch"])
        self.assertEqual(st_running["banner"], "")

    def test_existing_character_login_replay_scrubs_ip_and_password(self) -> None:
        secret_pw = "UltraSecretPass99"
        secret_ip = "203.0.113.42"
        profiles_path = Path(self.tmp.name) / "dod_profiles.json"
        creds_path = Path(self.tmp.name) / "dod_local_credentials.json"
        profiles_path.write_text(
            json.dumps(
                {
                    "active_character": "lyra",
                    "credentials_file": str(creds_path),
                    "profiles": {
                        "lyra": {"name": "Lyra", "race": "Elf", "class_name": "Mage"}
                    },
                }
            ),
            encoding="utf-8",
        )
        creds_path.write_text(
            json.dumps({"characters": {"lyra": {"account_or_name": "Lyra", "password": secret_pw}}}),
            encoding="utf-8",
        )
        cfg = BotConfig(
            db_path=str(Path(self.tmp.name) / "brain_login.db"),
            profiles_path=str(profiles_path),
            credentials_path=str(creds_path),
            non_combat_min_delay=0.0,
            non_combat_max_delay=0.0,
        )
        brain = BotBrain(cfg, clock=self.clock)
        try:
            sent_wire: list[dict[str, Any]] = []

            class DummyWriter:
                def is_closing(self) -> bool:
                    return False

                def write(self, data: bytes) -> None:
                    msg = json.loads(data.decode("utf-8"))
                    sent_wire.append(msg)
                    if brain._pending_capture is not None:
                        brain._pending_capture.done.set()

                async def drain(self) -> None:
                    return None

                def close(self) -> None:
                    return None

                async def wait_closed(self) -> None:
                    return None

            brain.writer = DummyWriter()  # type: ignore[assignment]
            brain.kill_switch_active = False
            brain.login.state = LoginState.WAIT_NAME
            brain.login._logged_in_event.clear()

            async def replay() -> None:
                # 1. Name prompt
                brain.on_incoming_line(
                    "Enter your character's name or type NEW:",
                    "Enter your character's name or type NEW:",
                )
                await asyncio.sleep(0.02)
                # 2. Password prompt
                brain.on_incoming_line("Password:", "Password:")
                await asyncio.sleep(0.02)
                # 3. Informational MOTD lines (IP MUST be scrubbed, NO reply sent!)
                for info_line in (
                    f"Last connected from: {secret_ip}",
                    "Welcome to Dawn of Demise!",
                    "Please obey the laws of the realm.",
                    "Wiki: https://wiki.dawnofdemise.example  Forum: https://forum.dawnofdemise.example",
                    "Recent Changes:",
                    "  * Fixed spell scaling.",
                    '"He who hesitates is lost." - Sage',
                ):
                    brain.on_incoming_line(info_line, info_line)
                    await asyncio.sleep(0.01)

                # Verify ONLY name and password have been sent so far (no response to info lines)
                cmds_before_enter = [m["cmd"] for m in sent_wire if "cmd" in m]
                self.assertEqual(cmds_before_enter, ["lyra", secret_pw])

                # 4. Press [ENTER] -> empty line with allow_empty=True
                brain.on_incoming_line("Press [ENTER]", "Press [ENTER]")
                await asyncio.sleep(0.02)

                # 5. Fading -> room desc -> first game prompt marks login complete
                brain.on_incoming_line(
                    "Fading from reality into the Dawn of Demise...",
                    "Fading from reality into the Dawn of Demise...",
                )
                await asyncio.sleep(0.01)
                brain.on_incoming_line("Temple Square", "Temple Square")
                await asyncio.sleep(0.01)
                brain.on_incoming_line(
                    "[41/41hp 58/129m 220/220mv Room: <#1716> ] >",
                    "[41/41hp 58/129m 220/220mv Room: <#1716> ] >",
                    is_prompt_hint=True,
                )
                await asyncio.sleep(0.02)

            asyncio.run(replay())
            self.assertTrue(brain.login.is_logged_in)

            cmd_packets = [m for m in sent_wire if "cmd" in m]
            self.assertEqual([m["cmd"] for m in cmd_packets], ["lyra", secret_pw, ""])
            self.assertTrue(cmd_packets[2].get("allow_empty"))

            # Verify password and IP NEVER appear in any SQLite table
            for table in ("raw_logs", "unknown_lines", "command_log", "bot_kv"):
                rows = brain.db.conn.execute(f"SELECT * FROM {table}").fetchall()
                blob = " ".join(str(dict(r)) for r in rows)
                self.assertNotIn(secret_pw, blob, f"Password leaked in {table}")
                self.assertNotIn(secret_ip, blob, f"IP leaked in {table}")
        finally:
            brain.db.close()

    def test_clean_quit_vs_unexpected_disconnect_and_unknown_screen(self) -> None:
        sent: list[str] = []
        halts: list[str] = []

        async def transport(cmd: str) -> list[str]:
            sent.append(cmd)
            return []

        gate = CommandGate(self.db, transport, clock=self.clock)
        sess = ActiveCharacterSession(
            profile=CharacterProfile(profile_id="lyra", name="Lyra"),
            credentials=CharacterCredentials("Lyra", "pw123"),
            trusted_players=frozenset(),
        )

        # Case A: Clean `quit` -> normal close, NO reconnect
        lm_quit = LoginManager(
            self.db, gate, lambda: sess, on_halt_and_report=halts.append, initially_logged_in=True
        )
        ok_quit = asyncio.run(lm_quit.send_quit())
        self.assertTrue(ok_quit)
        self.assertEqual(sent[-1], "quit")
        disc = lm_quit.on_mud_disconnected()
        self.assertTrue(disc["normal_quit"])
        self.assertFalse(disc["should_reconnect"])
        self.assertEqual(lm_quit.state, LoginState.LOGGED_OUT_CLEAN)
        self.assertIsNone(lm_quit.last_error)

        # Case B: Unexpected disconnect -> RECONNECTING -> ensure_logged_in completes
        lm_reconn = LoginManager(
            self.db, gate, lambda: sess, on_halt_and_report=halts.append, initially_logged_in=True
        )
        disc_unexp = lm_reconn.on_mud_disconnected()
        self.assertFalse(disc_unexp["normal_quit"])
        self.assertTrue(disc_unexp["should_reconnect"])
        self.assertEqual(lm_reconn.state, LoginState.RECONNECTING)

        async def run_reconnect() -> bool:
            lm_reconn.on_mud_reconnected()
            task = asyncio.create_task(lm_reconn.ensure_logged_in(timeout_sec=2.0))
            await lm_reconn.process_line("Enter your character's name or type NEW:")
            await lm_reconn.process_line("Password:")
            await lm_reconn.process_line("Press [ENTER]")
            await lm_reconn.process_line("[41/41hp 58/129m 220/220mv Room: <#1716> ] >")
            return await task

        self.assertTrue(asyncio.run(run_reconnect()))
        self.assertEqual(lm_reconn.state, LoginState.LOGGED_IN)

        # Case C: Unknown login screen ("already playing") -> log to unknown_lines, halt, never guess
        sent_before_unknown = len(sent)
        lm_unk = LoginManager(
            self.db, gate, lambda: sess, on_halt_and_report=halts.append, initially_logged_in=False
        )
        lm_unk.prepare_for_login()
        res_unk = asyncio.run(lm_unk.process_line("That character is already playing."))
        self.assertEqual(res_unk["action"], "aborted_unknown_screen")
        self.assertEqual(lm_unk.state, LoginState.ERROR_UNKNOWN_SCREEN)
        self.assertEqual(len(sent), sent_before_unknown)  # zero guesses sent
        self.assertTrue(any("already playing" in h for h in halts))
        self.assertFalse(asyncio.run(lm_unk.ensure_logged_in(timeout_sec=0.1)))
        rows = self.db.conn.execute(
            "SELECT plain_text FROM unknown_lines WHERE context_mode = 'login'"
        ).fetchall()
        self.assertTrue(any("already playing" in r["plain_text"] for r in rows))


if __name__ == "__main__":
    unittest.main()
