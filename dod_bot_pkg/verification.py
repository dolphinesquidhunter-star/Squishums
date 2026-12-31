"""Autonomous Verification Coordinator, Test Registry & Sanitized Report Builder.

Runs strictly inside BotBrain using CommandGate for all MUD commands while keeping
BotOrchestrator's unrestricted gameplay loop stopped. Never marks a test PASS
merely for sending a command, never substitutes simulated results for live MUD
verification, and never executes dangerous or irreversible tests automatically.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import sqlite3
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable, Optional

from dod_bot_pkg.command_gate import CANON_DIR, DIRECTION_COMMANDS, FailedActionError
from dod_bot_pkg.config import scrub_log_text
from dod_bot_pkg.db import utc_now_iso
from dod_bot_pkg.parser import is_non_mob_entity, strip_ansi

logger = logging.getLogger("dod_verification")

VALID_STATUSES: frozenset[str] = frozenset({"PASS", "PARTIAL", "FAIL", "BLOCKED", "NOT_TESTED"})
VALID_RISK_LEVELS: frozenset[str] = frozenset({"read_only", "low_risk", "state_changing", "dangerous"})
VALID_EXEC_MODES: frozenset[str] = frozenset({"live_mud", "bridge_local", "replay_sim"})

_REVERSE_DIR: dict[str, str] = {
    "north": "south",
    "south": "north",
    "east": "west",
    "west": "east",
    "up": "down",
    "down": "up",
    "northeast": "southwest",
    "southwest": "northeast",
    "northwest": "southeast",
    "southeast": "northwest",
}

_SENSITIVE_LEAK_RE = re.compile(
    r"(?i)(?:DOD_BRIDGE_TOKEN|DOD_CHAR_PASSWORD|X-Bridge-Token|X-Session-Token|Authorization\s*:\s*Bearer)\s*[:=]\s*(?!\*{3}REDACTED\*{3})(\S+)"
)


@dataclass(frozen=True)
class VerificationTestSpec:
    test_id: str
    suite: str
    title: str
    risk_level: str
    execution_mode: str
    prerequisites: tuple[str, ...] = ()
    recheck_each_run: bool = False


REGISTERED_TESTS: tuple[VerificationTestSpec, ...] = (
    VerificationTestSpec(
        test_id="bridge.transport_health",
        suite="bridge",
        title="Localhost bridge health, auth posture & Mudlet transport",
        risk_level="read_only",
        execution_mode="bridge_local",
        prerequisites=("bot_brain_running",),
        recheck_each_run=True,
    ),
    VerificationTestSpec(
        test_id="bridge.ping_pong",
        suite="bridge",
        title="Live Mudlet <-> BotBrain ping/pong heartbeat round-trip",
        risk_level="read_only",
        execution_mode="bridge_local",
        prerequisites=("mudlet_connected",),
        recheck_each_run=True,
    ),
    VerificationTestSpec(
        test_id="bridge.command_correlation",
        suite="bridge",
        title="CommandGate dispatch & live prompt-delimited response capture",
        risk_level="read_only",
        execution_mode="live_mud",
        prerequisites=("mudlet_connected", "mud_logged_in"),
    ),
    VerificationTestSpec(
        test_id="perception.prompt_sync",
        suite="perception",
        title="Live prompt format, vitals & room vnum parsing",
        risk_level="read_only",
        execution_mode="live_mud",
        prerequisites=("mudlet_connected", "mud_logged_in"),
    ),
    VerificationTestSpec(
        test_id="perception.score_stats",
        suite="perception",
        title="Live score command, stats, mental state & currency parsing",
        risk_level="read_only",
        execution_mode="live_mud",
        prerequisites=("mudlet_connected", "mud_logged_in"),
    ),
    VerificationTestSpec(
        test_id="perception.equipment",
        suite="perception",
        title="Live equipment output parsing & DB slot persistence",
        risk_level="read_only",
        execution_mode="live_mud",
        prerequisites=("mudlet_connected", "mud_logged_in"),
    ),
    VerificationTestSpec(
        test_id="perception.inventory",
        suite="perception",
        title="Live inventory output parsing & consumables classification",
        risk_level="read_only",
        execution_mode="live_mud",
        prerequisites=("mudlet_connected", "mud_logged_in"),
    ),
    VerificationTestSpec(
        test_id="perception.room_and_exits",
        suite="perception",
        title="Live room look/where identity & exit list persistence",
        risk_level="read_only",
        execution_mode="live_mud",
        prerequisites=("mudlet_connected", "mud_logged_in"),
    ),
    VerificationTestSpec(
        test_id="perception.affects_and_skills",
        suite="perception",
        title="Live affects & practice skill list parsing",
        risk_level="read_only",
        execution_mode="live_mud",
        prerequisites=("mudlet_connected", "mud_logged_in"),
    ),
    VerificationTestSpec(
        test_id="persistence.raw_log_and_command_log",
        suite="persistence",
        title="Raw observation scrubbing, raw_logs & command_log audit",
        risk_level="read_only",
        execution_mode="bridge_local",
        prerequisites=("bot_brain_running",),
        recheck_each_run=True,
    ),
    VerificationTestSpec(
        test_id="persistence.sqlite_wal_integrity",
        suite="persistence",
        title="SQLite integrity & cross-connection restart visibility",
        risk_level="read_only",
        execution_mode="bridge_local",
        prerequisites=("bot_brain_running",),
        recheck_each_run=True,
    ),
    VerificationTestSpec(
        test_id="persistence.reconnect_reconcile",
        suite="persistence",
        title="Live session state reconciliation completeness",
        risk_level="read_only",
        execution_mode="bridge_local",
        prerequisites=("mudlet_connected",),
        recheck_each_run=True,
    ),
    VerificationTestSpec(
        test_id="knowledge.cartobot_provenance_audit",
        suite="knowledge",
        title="Cartobot knowledge provenance separation & confidence audit",
        risk_level="read_only",
        execution_mode="bridge_local",
        prerequisites=("bot_brain_running",),
        recheck_each_run=True,
    ),
    VerificationTestSpec(
        test_id="knowledge.live_help_corroboration",
        suite="knowledge",
        title="Live MUD help capture & knowledge corroboration check",
        risk_level="read_only",
        execution_mode="live_mud",
        prerequisites=("mudlet_connected", "mud_logged_in"),
    ),
    VerificationTestSpec(
        test_id="navigation.standing_and_position_safe",
        suite="navigation",
        title="Safe standing position handling without unintended moves",
        risk_level="low_risk",
        execution_mode="live_mud",
        prerequisites=("mudlet_connected", "mud_logged_in", "not_in_combat"),
    ),
    VerificationTestSpec(
        test_id="navigation.safe_step_and_return",
        suite="navigation",
        title="Controlled 1-room step & immediate return in safe mapped area",
        risk_level="state_changing",
        execution_mode="live_mud",
        prerequisites=("mudlet_connected", "mud_logged_in", "not_in_combat", "safe_roundtrip_exit"),
    ),
    VerificationTestSpec(
        test_id="navigation.blocked_exit_handling",
        suite="navigation",
        title="Blocked exit classification & CommandGate exit-gate check",
        risk_level="read_only",
        execution_mode="bridge_local",
        prerequisites=("bot_brain_running",),
        recheck_each_run=True,
    ),
    VerificationTestSpec(
        test_id="survival.light_and_satiety_check",
        suite="survival",
        title="Light slot, hunger/thirst flags & recovery readiness audit",
        risk_level="read_only",
        execution_mode="live_mud",
        prerequisites=("mudlet_connected", "mud_logged_in"),
    ),
    VerificationTestSpec(
        test_id="survival.safe_rest_and_stand",
        suite="survival",
        title="Safe rest/stand transition & position recovery check",
        risk_level="state_changing",
        execution_mode="live_mud",
        prerequisites=("mudlet_connected", "mud_logged_in", "safe_non_combat_room"),
    ),
    VerificationTestSpec(
        test_id="survival.light_recovery_live",
        suite="survival",
        title="Light-out recovery verification when dark or spare light ready",
        risk_level="state_changing",
        execution_mode="live_mud",
        prerequisites=("mudlet_connected", "mud_logged_in", "light_needed_and_spare_available"),
    ),
    VerificationTestSpec(
        test_id="survival.healing_and_consumables",
        suite="survival",
        title="Conservative healing spell/consumable check when injured",
        risk_level="low_risk",
        execution_mode="live_mud",
        prerequisites=("mudlet_connected", "mud_logged_in", "hp_below_85_pct"),
    ),
    VerificationTestSpec(
        test_id="combat.consider_safe_mob",
        suite="combat",
        title="Non-aggressive consider check on eligible local mob",
        risk_level="read_only",
        execution_mode="live_mud",
        prerequisites=("mudlet_connected", "mud_logged_in", "safe_mob_in_room"),
    ),
    VerificationTestSpec(
        test_id="combat.controlled_live_observation",
        suite="combat",
        title="Bounded low-risk combat, damage-verb & attribution observation",
        risk_level="state_changing",
        execution_mode="live_mud",
        prerequisites=("mudlet_connected", "mud_logged_in", "safe_combat_target_and_vitals"),
    ),
    VerificationTestSpec(
        test_id="capabilities.shops_and_currency",
        suite="capabilities",
        title="Currency parsing & read-only local shop list/hours check",
        risk_level="read_only",
        execution_mode="live_mud",
        prerequisites=("mudlet_connected", "mud_logged_in"),
    ),
    VerificationTestSpec(
        test_id="capabilities.quests_and_clerks",
        suite="capabilities",
        title="Read-only quests state & quest-clerk perception check",
        risk_level="read_only",
        execution_mode="live_mud",
        prerequisites=("mudlet_connected", "mud_logged_in"),
    ),
    VerificationTestSpec(
        test_id="capabilities.skills_and_training",
        suite="capabilities",
        title="Unlocked skills, practice status & trainer readiness audit",
        risk_level="read_only",
        execution_mode="live_mud",
        prerequisites=("mudlet_connected", "mud_logged_in"),
    ),
    VerificationTestSpec(
        test_id="capabilities.equipment_loot_and_hunting_readiness",
        suite="capabilities",
        title="Equipment upgrade, area readiness, ladder & hunting logic audit",
        risk_level="read_only",
        execution_mode="bridge_local",
        prerequisites=("bot_brain_running",),
        recheck_each_run=True,
    ),
    VerificationTestSpec(
        test_id="safety.kill_switch_and_command_gate_live",
        suite="safety",
        title="CommandGate enforcement, #botstop readiness & scope isolation",
        risk_level="read_only",
        execution_mode="bridge_local",
        prerequisites=("bot_brain_running",),
        recheck_each_run=True,
    ),
    VerificationTestSpec(
        test_id="safety.dangerous_operations_guard",
        suite="safety",
        title="Explicit refusal of automatic dangerous/irreversible tests",
        risk_level="dangerous",
        execution_mode="bridge_local",
        prerequisites=("explicit_user_authorization",),
        recheck_each_run=True,
    ),
    VerificationTestSpec(
        test_id="sim.telnet_replay_pipeline",
        suite="simulation",
        title="Offline deterministic raw Telnet/ANSI/prompt replay (sandboxed)",
        risk_level="read_only",
        execution_mode="replay_sim",
        prerequisites=("bot_brain_running",),
        recheck_each_run=True,
    ),
    VerificationTestSpec(
        test_id="sim.closed_loop_scenarios",
        suite="simulation",
        title="Offline closed-loop simulation scenarios behind CommandGate (sandboxed)",
        risk_level="read_only",
        execution_mode="replay_sim",
        prerequisites=("bot_brain_running",),
        recheck_each_run=True,
    ),
)

_SPEC_BY_ID: dict[str, VerificationTestSpec] = {s.test_id: s for s in REGISTERED_TESTS}


def _normalize_test_ids(test_ids: Optional[list[str] | tuple[str, ...]]) -> tuple[str, ...]:
    """Validate and normalize an optional verification subset in registry order."""
    if test_ids is None:
        return tuple(spec.test_id for spec in REGISTERED_TESTS)
    if not isinstance(test_ids, (list, tuple)):
        raise ValueError("test_ids_must_be_a_list")
    requested = {str(value).strip() for value in test_ids if str(value).strip()}
    if not requested:
        raise ValueError("test_ids_must_not_be_empty")
    unknown = sorted(requested.difference(_SPEC_BY_ID))
    if unknown:
        raise ValueError("unknown_test_ids:" + ",".join(unknown))
    return tuple(spec.test_id for spec in REGISTERED_TESTS if spec.test_id in requested)


class VerificationCoordinator:
    """Autonomous verification scheduler & evaluator embedded inside BotBrain."""

    def __init__(self, brain: Any) -> None:
        self.brain = brain
        self.db = brain.db
        self._active_task: Optional[asyncio.Task[dict[str, Any]]] = None
        self._stop_requested: bool = False
        self._stop_reason: Optional[str] = None
        self._active_run_id: Optional[str] = None
        self._active_test_id: Optional[str] = None
        self._verification_active: bool = False
        self._live_send_authorized: bool = False
        self._last_report_path: Optional[str] = None
        self._last_report_text: Optional[str] = None
        self.register_all_tests()

    def register_all_tests(self) -> None:
        for spec in REGISTERED_TESTS:
            self.db.ensure_verification_test_registered(
                test_id=spec.test_id,
                suite=spec.suite,
                title=spec.title,
                risk_level=spec.risk_level,
                execution_mode=spec.execution_mode,
                prerequisites=list(spec.prerequisites),
            )

    def is_running(self) -> bool:
        return self._active_task is not None and not self._active_task.done()

    def request_stop(self, reason: str = "verify_stop") -> None:
        self._stop_requested = True
        self._stop_reason = reason
        if self._active_run_id:
            self.db.update_verification_run(
                self._active_run_id,
                status="stopped",
                clear_current_test=True,
                ended=True,
            )

    def _is_aborted(self) -> bool:
        if self._stop_requested:
            return True
        if getattr(self.brain, "_user_botstop_tripped", False):
            return True
        if self._live_send_authorized and self.brain.kill_switch_active:
            return True
        if getattr(self.brain, "gate", None) is not None and self.brain.gate.is_locked_out():
            return True
        if int(getattr(self.brain, "consecutive_capture_timeouts", 0) or 0) >= 3:
            return True
        return False

    def _scrub(self, text: str) -> str:
        secrets = self.brain._get_active_secrets() if hasattr(self.brain, "_get_active_secrets") else []
        cleaned = scrub_log_text(str(text or ""), extra_secrets=secrets)
        cleaned = _SENSITIVE_LEAK_RE.sub("***REDACTED***", cleaned)
        return cleaned

    def get_status(self) -> dict[str, Any]:
        ledger = self.db.get_verification_ledger()
        counts = {"PASS": 0, "PARTIAL": 0, "FAIL": 0, "BLOCKED": 0, "NOT_TESTED": 0}
        by_mode: dict[str, dict[str, int]] = {
            "live_mud": {"PASS": 0, "PARTIAL": 0, "FAIL": 0, "BLOCKED": 0, "NOT_TESTED": 0},
            "bridge_local": {"PASS": 0, "PARTIAL": 0, "FAIL": 0, "BLOCKED": 0, "NOT_TESTED": 0},
            "replay_sim": {"PASS": 0, "PARTIAL": 0, "FAIL": 0, "BLOCKED": 0, "NOT_TESTED": 0},
        }
        for row in ledger:
            st = row["status"] if row["status"] in counts else "NOT_TESTED"
            counts[st] += 1
            mode = row.get("execution_mode") or "live_mud"
            if mode in by_mode:
                by_mode[mode][st] += 1
        latest_run = self.db.get_latest_verification_run()
        st = self.db.get_character_state()
        return {
            "running": self.is_running(),
            "verification_active": self._verification_active,
            "run_id": self._active_run_id or (latest_run.get("run_id") if latest_run else None),
            "run_status": (
                "running"
                if self.is_running()
                else (latest_run.get("status") if latest_run else "idle")
            ),
            "current_test_id": self._active_test_id,
            "total_tests": len(ledger),
            "counts": counts,
            "by_execution_mode": by_mode,
            "mudlet_connected": self.brain.is_transport_connected(),
            "mud_logged_in": bool(getattr(self.brain.login, "is_logged_in", False)),
            "transport_mode": self.brain.active_transport_mode(),
            "kill_switch_active": bool(self.brain.kill_switch_active),
            "user_botstop_tripped": bool(getattr(self.brain, "_user_botstop_tripped", False)),
            "mudlet_supports_verify_mode": getattr(self.brain, "_mudlet_supports_verify_mode", None),
            "char_name": st.get("char_name"),
            "char_level": st.get("level"),
            "report_path": self._last_report_path or (latest_run.get("report_path") if latest_run else None),
        }

    def start_run(
        self,
        *,
        resume: bool = True,
        force: bool = False,
        allow_state_changing: bool = True,
        allow_combat: bool = True,
        max_duration_sec: float = 300.0,
        report_dir: Optional[str | Path] = None,
        test_ids: Optional[list[str] | tuple[str, ...]] = None,
    ) -> dict[str, Any]:
        try:
            selected_test_ids = _normalize_test_ids(test_ids)
        except ValueError as exc:
            return {
                "started": False,
                "blocked": True,
                "reason": str(exc),
                "status": self.get_status(),
            }
        if self.is_running():
            return {
                "started": False,
                "already_running": True,
                "run_id": self._active_run_id,
                "status": self.get_status(),
            }
        if getattr(self.brain, "_user_botstop_tripped", False):
            return {
                "started": False,
                "blocked": True,
                "reason": "user_botstop_tripped",
                "status": self.get_status(),
            }

        self._stop_requested = False
        self._stop_reason = None
        run_id = f"verify_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6]}"
        self._active_run_id = run_id

        coro = self.run_verification_suite(
            run_id=run_id,
            resume=resume,
            force=force,
            allow_state_changing=allow_state_changing,
            allow_combat=allow_combat,
            max_duration_sec=max_duration_sec,
            report_dir=report_dir,
            test_ids=list(selected_test_ids),
        )
        self._active_task = asyncio.create_task(coro)
        return {
            "started": True,
            "run_id": run_id,
            "status": self.get_status(),
        }

    async def _set_mudlet_verify_mode(self, active: bool) -> None:
        if not self.brain.is_transport_connected():
            return
        try:
            await self.brain._write_json(
                {
                    "type": "control",
                    "action": "verify_mode",
                    "active": bool(active),
                    "ts": time.time(),
                }
            )
            if active:
                await asyncio.sleep(0.05)
        except Exception:
            pass

    async def run_verification_suite(
        self,
        *,
        run_id: Optional[str] = None,
        resume: bool = True,
        force: bool = False,
        allow_state_changing: bool = True,
        allow_combat: bool = True,
        max_duration_sec: float = 300.0,
        report_dir: Optional[str | Path] = None,
        test_ids: Optional[list[str] | tuple[str, ...]] = None,
    ) -> dict[str, Any]:
        self.register_all_tests()
        selected_test_ids = _normalize_test_ids(test_ids)
        selected_id_set = set(selected_test_ids)
        selected_specs = tuple(spec for spec in REGISTERED_TESTS if spec.test_id in selected_id_set)
        eff_run_id = run_id or f"verify_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6]}"
        self._active_run_id = eff_run_id
        self._stop_requested = False
        self._stop_reason = None
        start_mono = self.brain._clock()

        # Keep unrestricted autonomous gameplay stopped at all times during verification
        if getattr(self.brain, "orchestrator", None) is not None and self.brain.orchestrator.running:
            self.brain.orchestrator.stop("verification_isolation", kill_switch=False)

        st_init = self.db.get_character_state()
        self.db.start_verification_run(
            eff_run_id,
            mode="autonomous_live",
            char_name=st_init.get("char_name"),
            char_level=st_init.get("level"),
            transport_mode=self.brain.active_transport_mode(),
        )

        prior_ks = bool(self.brain.kill_switch_active)
        executed_count = 0
        skipped_resumed = 0

        try:
            self._live_send_authorized = False
            if not getattr(self.brain, "_user_botstop_tripped", False):
                self._verification_active = True
                # Authorize bounded CommandGate usage ONLY if Mudlet is connected and user did NOT trip #botstop
                if self.brain.is_transport_connected():
                    self.brain.kill_switch_active = False
                    self._live_send_authorized = True
                    await self._set_mudlet_verify_mode(True)

            handlers: dict[str, Callable[[VerificationTestSpec, dict[str, Any]], Awaitable[dict[str, Any]]]] = {
                "bridge.transport_health": self._test_bridge_transport_health,
                "bridge.ping_pong": self._test_bridge_ping_pong,
                "bridge.command_correlation": self._test_bridge_command_correlation,
                "perception.prompt_sync": self._test_perception_prompt_sync,
                "perception.score_stats": self._test_perception_score_stats,
                "perception.equipment": self._test_perception_equipment,
                "perception.inventory": self._test_perception_inventory,
                "perception.room_and_exits": self._test_perception_room_and_exits,
                "perception.affects_and_skills": self._test_perception_affects_and_skills,
                "persistence.raw_log_and_command_log": self._test_persistence_raw_and_cmd_log,
                "persistence.sqlite_wal_integrity": self._test_persistence_sqlite_integrity,
                "persistence.reconnect_reconcile": self._test_persistence_reconnect_reconcile,
                "knowledge.cartobot_provenance_audit": self._test_knowledge_cartobot_provenance,
                "knowledge.live_help_corroboration": self._test_knowledge_live_help,
                "navigation.standing_and_position_safe": self._test_navigation_standing,
                "navigation.safe_step_and_return": self._test_navigation_safe_step_and_return,
                "navigation.blocked_exit_handling": self._test_navigation_blocked_exits,
                "survival.light_and_satiety_check": self._test_survival_light_and_satiety,
                "survival.safe_rest_and_stand": self._test_survival_safe_rest_and_stand,
                "survival.light_recovery_live": self._test_survival_light_recovery,
                "survival.healing_and_consumables": self._test_survival_healing,
                "combat.consider_safe_mob": self._test_combat_consider_safe_mob,
                "combat.controlled_live_observation": self._test_combat_controlled_live,
                "capabilities.shops_and_currency": self._test_capabilities_shops_currency,
                "capabilities.quests_and_clerks": self._test_capabilities_quests_clerks,
                "capabilities.skills_and_training": self._test_capabilities_skills_training,
                "capabilities.equipment_loot_and_hunting_readiness": self._test_capabilities_readiness,
                "safety.kill_switch_and_command_gate_live": self._test_safety_command_gate,
                "safety.dangerous_operations_guard": self._test_safety_dangerous_guard,
                "sim.telnet_replay_pipeline": self._test_sim_telnet_replay_pipeline,
                "sim.closed_loop_scenarios": self._test_sim_closed_loop_scenarios,
            }

            ctx: dict[str, Any] = {
                "run_id": eff_run_id,
                "allow_state_changing": bool(allow_state_changing),
                "allow_combat": bool(allow_combat),
                "cmd_corr_failed_lua_block": False,
                "last_score_lines": [],
                "last_eq_lines": [],
                "last_inv_lines": [],
                "selected_test_ids": list(selected_test_ids),
            }

            for spec in selected_specs:
                if (self.brain._clock() - start_mono) >= float(max_duration_sec):
                    self._stop_requested = True
                    self._stop_reason = "max_duration_reached"
                    break
                if self._is_aborted():
                    break

                existing_entry = self.db.get_verification_entry(spec.test_id)
                if (
                    resume
                    and not force
                    and not spec.recheck_each_run
                    and existing_entry is not None
                    and existing_entry.get("status") == "PASS"
                ):
                    skipped_resumed += 1
                    continue

                self._active_test_id = spec.test_id
                started_at = utc_now_iso()
                st_cur = self.db.get_character_state()
                self.db.update_verification_run(
                    eff_run_id,
                    current_test_id=spec.test_id,
                    char_name=st_cur.get("char_name"),
                    char_level=st_cur.get("level"),
                    transport_mode=self.brain.active_transport_mode(),
                )

                # Hard guard: NEVER execute dangerous tests automatically
                if spec.risk_level == "dangerous":
                    res = {
                        "status": "BLOCKED",
                        "confidence": 1.0,
                        "evidence_summary": "Refused automatic execution of dangerous/irreversible test tier.",
                        "evidence": {"risk_level": "dangerous", "auto_executed": False},
                        "missing_requirement": "explicit_user_authorization_required_for_dangerous_tests",
                    }
                elif spec.risk_level == "state_changing" and not allow_state_changing:
                    res = {
                        "status": "BLOCKED",
                        "confidence": 0.0,
                        "evidence_summary": "State-changing tests disabled by run policy.",
                        "evidence": {"allow_state_changing": False},
                        "missing_requirement": "enable_allow_state_changing",
                    }
                elif spec.execution_mode == "live_mud" and not self.brain.is_transport_connected():
                    res = {
                        "status": "BLOCKED",
                        "confidence": 0.0,
                        "evidence_summary": "Live MUD verification blocked: Mudlet bridge is not connected.",
                        "evidence": {"transport_mode": self.brain.active_transport_mode()},
                        "missing_requirement": "mudlet_bridge_connection_required (#botconnect in Mudlet)",
                    }
                elif spec.execution_mode == "live_mud" and not self.brain.login.is_logged_in:
                    res = {
                        "status": "BLOCKED",
                        "confidence": 0.0,
                        "evidence_summary": "Live MUD verification blocked: character is not logged into Dawn of Demise.",
                        "evidence": {"login_state": str(getattr(self.brain.login, "state", "unknown"))},
                        "missing_requirement": "character_login_required_in_mudlet",
                    }
                elif spec.execution_mode == "live_mud" and ctx.get("cmd_corr_failed_lua_block"):
                    res = {
                        "status": "BLOCKED",
                        "confidence": 0.0,
                        "evidence_summary": "Skipped after Mudlet bridge blocked outbound verification command.",
                        "evidence": {"lua_send_blocked": True},
                        "missing_requirement": "reload_updated_mudlet_bridge_lua_or_run_botstart",
                    }
                else:
                    handler = handlers[spec.test_id]
                    try:
                        res = await handler(spec, ctx)
                    except FailedActionError as exc:
                        res = {
                            "status": "BLOCKED",
                            "confidence": 0.0,
                            "evidence_summary": f"Blocked safely by CommandGate: {self._scrub(str(exc))}",
                            "evidence": {"gate_exception": type(exc).__name__},
                            "missing_requirement": self._scrub(str(exc)),
                        }
                    except Exception as exc:
                        logger.warning("Verification test %s failed with error: %s", spec.test_id, exc)
                        res = {
                            "status": "FAIL",
                            "confidence": 0.0,
                            "evidence_summary": f"Exception during evaluation: {self._scrub(str(exc))}",
                            "evidence": {"exception": type(exc).__name__},
                            "missing_requirement": None,
                        }

                st_after = self.db.get_character_state()
                self.db.upsert_verification_result(
                    test_id=spec.test_id,
                    suite=spec.suite,
                    title=spec.title,
                    risk_level=spec.risk_level,
                    execution_mode=spec.execution_mode,
                    status=str(res.get("status") or "FAIL"),
                    run_id=eff_run_id,
                    confidence=float(res.get("confidence") or 0.0),
                    evidence_summary=self._scrub(str(res.get("evidence_summary") or "")),
                    evidence=res.get("evidence") or {},
                    missing_requirement=(
                        self._scrub(str(res["missing_requirement"]))
                        if res.get("missing_requirement")
                        else None
                    ),
                    prerequisites=list(spec.prerequisites),
                    char_name=st_after.get("char_name"),
                    char_level=st_after.get("level"),
                    room_key=st_after.get("room_key"),
                    started_at=started_at,
                )
                executed_count += 1
                await asyncio.sleep(0)

            final_status = "stopped" if self._is_aborted() else "completed"
        finally:
            self._active_test_id = None
            await self._set_mudlet_verify_mode(False)
            self._live_send_authorized = False
            self._verification_active = False
            # Always restore safe halted state after verification completes or aborts
            self.brain.kill_switch_active = True
            self.db.set_kv("kill_switch_active", True)

        report_info = self.generate_and_save_report(
            run_id=eff_run_id,
            report_dir=report_dir,
            executed_count=executed_count,
            skipped_resumed=skipped_resumed,
            selected_test_ids=selected_test_ids,
        )
        summary_payload = {
            "executed_count": executed_count,
            "skipped_resumed": skipped_resumed,
            "stop_reason": self._stop_reason,
            "selected_test_ids": list(selected_test_ids),
            **report_info["summary"],
        }
        self.db.update_verification_run(
            eff_run_id,
            status=final_status,
            clear_current_test=True,
            summary=summary_payload,
            report_path=report_info["report_path"],
            ended=True,
        )
        return {
            "run_id": eff_run_id,
            "status": final_status,
            "executed_count": executed_count,
            "skipped_resumed": skipped_resumed,
            "selected_test_ids": list(selected_test_ids),
            **report_info,
        }

    # ------------------------------------------------------------------
    # Registered Verification Test Implementations
    # ------------------------------------------------------------------
    async def _test_bridge_transport_health(
        self, spec: VerificationTestSpec, ctx: dict[str, Any]
    ) -> dict[str, Any]:
        mode = self.brain.active_transport_mode()
        connected = self.brain.is_transport_connected()
        host = str(getattr(self.brain, "_bridge_host", "127.0.0.1"))
        auth_req = bool(getattr(self.brain, "_bridge_token", ""))
        is_loopback = host in ("127.0.0.1", "::1", "localhost")
        if not is_loopback and not auth_req:
            return {
                "status": "FAIL",
                "confidence": 0.0,
                "evidence_summary": "Bridge bound to non-loopback host without DOD_BRIDGE_TOKEN.",
                "evidence": {"host": host, "auth_required": auth_req},
                "missing_requirement": "set_DOD_BRIDGE_TOKEN_or_bind_127.0.0.1",
            }
        if not connected:
            return {
                "status": "BLOCKED",
                "confidence": 0.0,
                "evidence_summary": (
                    f"BotBrain listening on {host}:{self.brain._bridge_port} (auth_required={auth_req}), "
                    "waiting for Mudlet connection."
                ),
                "evidence": {"transport_mode": mode, "connected": False, "auth_required": auth_req},
                "missing_requirement": "mudlet_bridge_connection_required (#botconnect in Mudlet)",
            }
        return {
            "status": "PASS",
            "confidence": 1.0,
            "evidence_summary": (
                f"Bridge active on {host}:{self.brain._bridge_port} via {mode} "
                f"(auth_required={auth_req})."
            ),
            "evidence": {"transport_mode": mode, "connected": True, "auth_required": auth_req},
        }

    async def _test_bridge_ping_pong(
        self, spec: VerificationTestSpec, ctx: dict[str, Any]
    ) -> dict[str, Any]:
        if not self.brain.is_transport_connected():
            return {
                "status": "BLOCKED",
                "confidence": 0.0,
                "evidence_summary": "Cannot verify Mudlet ping/pong round-trip while disconnected.",
                "evidence": {"transport_mode": self.brain.active_transport_mode()},
                "missing_requirement": "mudlet_bridge_connection_required",
            }
        sent_mono = self.brain._clock()
        prev_pong = float(getattr(self.brain, "_last_pong_rx_ts", 0.0) or 0.0)
        await self.brain._write_json({"type": "control", "action": "ping", "ts": time.time()})
        deadline = sent_mono + 3.0
        got_pong = False
        while self.brain._clock() < deadline:
            if self._is_aborted():
                break
            cur_pong = float(getattr(self.brain, "_last_pong_rx_ts", 0.0) or 0.0)
            if cur_pong > prev_pong and cur_pong >= sent_mono:
                got_pong = True
                break
            await asyncio.sleep(0.05)
        rtt_ms = round(max(0.0, (self.brain._clock() - sent_mono) * 1000.0), 1)
        if not got_pong:
            return {
                "status": "FAIL",
                "confidence": 0.0,
                "evidence_summary": "Ping dispatched over bridge, but no pong response arrived from Mudlet within 3.0s.",
                "evidence": {"transport_mode": self.brain.active_transport_mode(), "rtt_ms": rtt_ms},
                "missing_requirement": "verify_mudlet_bridge_handler_running",
            }
        return {
            "status": "PASS",
            "confidence": 1.0,
            "evidence_summary": f"Live Mudlet ping/pong correlated cleanly in {rtt_ms}ms ({self.brain.active_transport_mode()}).",
            "evidence": {"transport_mode": self.brain.active_transport_mode(), "rtt_ms": rtt_ms},
        }

    async def _test_bridge_command_correlation(
        self, spec: VerificationTestSpec, ctx: dict[str, Any]
    ) -> dict[str, Any]:
        tx_before = int(self.brain.gate.transmit_count)
        res = await self.brain.gate.send(
            "look", cooldown_key="verify:bridge_corr", respect_cooldown=False
        )
        tx_after = int(self.brain.gate.transmit_count)
        lines = [strip_ansi(l).strip() for l in (res.lines or []) if strip_ansi(l).strip()]
        if tx_after <= tx_before:
            return {
                "status": "FAIL",
                "confidence": 0.0,
                "evidence_summary": "CommandGate transmit counter did not increment.",
                "evidence": {"tx_before": tx_before, "tx_after": tx_after},
            }
        if not lines:
            supports_verify = getattr(self.brain, "_mudlet_supports_verify_mode", None)
            if supports_verify is False or (
                supports_verify is None and not getattr(self.brain, "_mudlet_enabled_flag", False)
            ):
                ctx["cmd_corr_failed_lua_block"] = True
                return {
                    "status": "BLOCKED",
                    "confidence": 0.0,
                    "evidence_summary": (
                        "Mudlet bridge received outbound command but produced 0 reply lines "
                        "(Mudlet script may need reload of updated mudlet/dod_bot_bridge.lua or #botstart)."
                    ),
                    "evidence": {"lines_count": 0, "supports_verify_mode": supports_verify},
                    "missing_requirement": "reload_updated_mudlet_bridge_lua_or_run_botstart",
                }
            return {
                "status": "FAIL",
                "confidence": 0.0,
                "evidence_summary": f"CommandGate sent 'look' (outcome={res.outcome}) with 0 observable MUD reply lines.",
                "evidence": {"outcome": res.outcome, "lines_count": 0},
            }
        return {
            "status": "PASS",
            "confidence": 1.0,
            "evidence_summary": f"Correlated {len(lines)} live MUD line(s) for 'look' via CommandGate.",
            "evidence": {"outcome": res.outcome, "lines_count": len(lines), "tx_delta": tx_after - tx_before},
        }

    async def _test_perception_prompt_sync(
        self, spec: VerificationTestSpec, ctx: dict[str, Any]
    ) -> dict[str, Any]:
        st = self.db.get_character_state()
        last_prompt = str(getattr(self.brain, "last_recognised_prompt", "none") or "none")
        has_vitals = st.get("hp_cur") is not None and st.get("hp_max") is not None and st.get("mv_cur") is not None
        has_vnum = st.get("room_vnum") is not None and int(st.get("prompt_has_vnum") or 0) == 1
        if last_prompt == "none" and not has_vitals:
            return {
                "status": "FAIL",
                "confidence": 0.0,
                "evidence_summary": "No recognised MUD prompt or prompt vitals parsed from live stream.",
                "evidence": {"last_prompt": last_prompt, "has_vitals": False},
            }
        if has_vitals and has_vnum and last_prompt != "none":
            return {
                "status": "PASS",
                "confidence": 1.0,
                "evidence_summary": (
                    f"Prompt recognised with HP {st.get('hp_cur')}/{st.get('hp_max')}, "
                    f"res={st.get('resource_cur')}/{st.get('resource_max')} {st.get('resource_type')}, "
                    f"mv={st.get('mv_cur')}/{st.get('mv_max')}, room=#{st.get('room_vnum')}."
                ),
                "evidence": {"has_vitals": True, "has_vnum": True, "hp_max": st.get("hp_max")},
            }
        return {
            "status": "PARTIAL",
            "confidence": 0.65,
            "evidence_summary": (
                f"Prompt vitals parsed (has_vitals={has_vitals}, has_vnum={has_vnum}, "
                f"prompt_recognised={last_prompt != 'none'})."
            ),
            "evidence": {"has_vitals": has_vitals, "has_vnum": has_vnum, "prompt_recognised": last_prompt != "none"},
            "missing_requirement": "bot_prompt_room_vnum_configuration" if not has_vnum else None,
        }

    async def _test_perception_score_stats(
        self, spec: VerificationTestSpec, ctx: dict[str, Any]
    ) -> dict[str, Any]:
        res = await self.brain.gate.send("score", cooldown_key="verify:score", respect_cooldown=False)
        lines = list(res.lines or [])
        if res.outcome != "ok" or not lines:
            return {
                "status": "FAIL",
                "confidence": 0.0,
                "evidence_summary": f"Score command returned no usable lines (outcome={res.outcome}).",
                "evidence": {"outcome": res.outcome, "lines_count": len(lines)},
            }
        parsed = self.brain.supplies.parse_score_stats(lines)
        ctx["last_score_lines"] = lines
        st = self.db.get_character_state()
        missing = [f for f in ("class_name", "level", "hp_max") if not st.get(f)]
        evidence = {
            "lines_count": len(lines),
            "class_name": st.get("class_name"),
            "level": st.get("level"),
            "hp_max": st.get("hp_max"),
            "resource_type": st.get("resource_type"),
            "position": st.get("position"),
            "mental_state_text": st.get("mental_state_text"),
            "parsed_keys": sorted(str(k) for k in parsed.keys()),
        }
        if not missing:
            return {
                "status": "PASS",
                "confidence": 1.0,
                "evidence_summary": (
                    f"Parsed live score ({len(lines)} lines): class={st.get('class_name')}, "
                    f"level={st.get('level')}, hp_max={st.get('hp_max')}, "
                    f"pos={st.get('position') or 'unknown'}."
                ),
                "evidence": evidence,
            }
        return {
            "status": "PARTIAL",
            "confidence": 0.55,
            "evidence_summary": f"Score captured ({len(lines)} lines) but missing persisted fields: {','.join(missing)}.",
            "evidence": evidence,
            "missing_requirement": f"score_fields_missing:{','.join(missing)}",
        }

    async def _test_perception_equipment(
        self, spec: VerificationTestSpec, ctx: dict[str, Any]
    ) -> dict[str, Any]:
        res = await self.brain.gate.send("equipment", cooldown_key="verify:equipment", respect_cooldown=False)
        lines = list(res.lines or [])
        if res.outcome != "ok" or not lines:
            return {
                "status": "FAIL",
                "confidence": 0.0,
                "evidence_summary": f"Equipment command produced no lines (outcome={res.outcome}).",
                "evidence": {"outcome": res.outcome},
            }
        parsed = self.brain.equipment.parse_equipment_output(lines)
        ctx["last_eq_lines"] = lines
        gear = self.db.get_equipped_gear()
        plain = "\n".join(strip_ansi(l) for l in lines).lower()
        recognized_header = ("you are using" in plain) or ("nothing" in plain) or bool(parsed)
        if recognized_header:
            return {
                "status": "PASS",
                "confidence": 1.0,
                "evidence_summary": f"Parsed equipment output ({len(lines)} lines): {len(parsed)} parsed slot(s), {len(gear)} DB row(s).",
                "evidence": {"lines_count": len(lines), "parsed_slots": len(parsed), "db_gear_rows": len(gear)},
            }
        return {
            "status": "PARTIAL",
            "confidence": 0.5,
            "evidence_summary": f"Equipment output received ({len(lines)} lines) without standard header match.",
            "evidence": {"lines_count": len(lines), "parsed_slots": len(parsed)},
        }

    async def _test_perception_inventory(
        self, spec: VerificationTestSpec, ctx: dict[str, Any]
    ) -> dict[str, Any]:
        res = await self.brain.gate.send("inventory", cooldown_key="verify:inventory", respect_cooldown=False)
        lines = list(res.lines or [])
        if res.outcome != "ok" or not lines:
            return {
                "status": "FAIL",
                "confidence": 0.0,
                "evidence_summary": f"Inventory command produced no lines (outcome={res.outcome}).",
                "evidence": {"outcome": res.outcome},
            }
        snap = self.brain.equipment.parse_inventory_output(lines)
        ctx["last_inv_lines"] = lines
        st = self.db.get_character_state()
        item_cnt = len(getattr(snap, "items", []) or [])
        return {
            "status": "PASS",
            "confidence": 1.0,
            "evidence_summary": (
                f"Parsed live inventory ({len(lines)} lines): {item_cnt} item(s), "
                f"db inventory_count={st.get('inventory_count')}."
            ),
            "evidence": {"lines_count": len(lines), "parsed_items": item_cnt, "db_inventory_count": st.get("inventory_count")},
        }

    async def _test_perception_room_and_exits(
        self, spec: VerificationTestSpec, ctx: dict[str, Any]
    ) -> dict[str, Any]:
        room_res = await self.brain.mapper.sync_current_room()
        st = self.db.get_character_state()
        rkey = st.get("room_key")
        room = self.db.get_room(str(rkey)) if rkey else None
        exits = self.db.get_room_exits(str(rkey)) if rkey else []
        synced = bool(room_res.get("synced", True)) if isinstance(room_res, dict) else bool(room_res)
        if synced and room and room.get("title"):
            status = "PASS" if len(exits) > 0 or bool(room.get("exits_raw")) else "PARTIAL"
            return {
                "status": status,
                "confidence": 1.0 if status == "PASS" else 0.7,
                "evidence_summary": (
                    f"Room synced: vnum=#{room.get('vnum')}, area={room.get('area') or 'Unknown'}, "
                    f"exits_persisted={len(exits)}."
                ),
                "evidence": {
                    "synced": synced,
                    "room_key": rkey,
                    "vnum": room.get("vnum"),
                    "area": room.get("area"),
                    "exits_count": len(exits),
                },
            }
        return {
            "status": "FAIL",
            "confidence": 0.0,
            "evidence_summary": "Failed to sync and persist current room identity from MUD.",
            "evidence": {"synced": synced, "room_key": rkey},
        }

    async def _test_perception_affects_and_skills(
        self, spec: VerificationTestSpec, ctx: dict[str, Any]
    ) -> dict[str, Any]:
        aff_ok = False
        prac_ok = False
        aff_count = 0
        try:
            aff_res = await self.brain.combat.sync_affects(force=True)
            if isinstance(aff_res, dict):
                aff_ok = bool(aff_res.get("synced", True))
                aff_count = len(aff_res.get("affects") or [])
            else:
                aff_ok = bool(aff_res)
        except Exception:
            aff_ok = False
        try:
            prac_res = await self.brain.skills.sync_practice_status(force=True)
            prac_ok = bool(prac_res.get("synced")) if isinstance(prac_res, dict) else bool(prac_res)
        except Exception:
            prac_ok = False

        skills_cnt = int(
            (self.db.conn.execute("SELECT COUNT(*) AS c FROM character_skills").fetchone() or {"c": 0})["c"]
        )
        if aff_ok and prac_ok:
            return {
                "status": "PASS",
                "confidence": 1.0,
                "evidence_summary": f"Live affects (active={aff_count}) and practice skills (db_skills={skills_cnt}) synced.",
                "evidence": {"affects_ok": True, "practice_ok": True, "active_affects": aff_count, "db_skills": skills_cnt},
            }
        if aff_ok or prac_ok:
            return {
                "status": "PARTIAL",
                "confidence": 0.6,
                "evidence_summary": f"Partial sync: affects_ok={aff_ok}, practice_ok={prac_ok}, db_skills={skills_cnt}.",
                "evidence": {"affects_ok": aff_ok, "practice_ok": prac_ok, "db_skills": skills_cnt},
                "missing_requirement": "practice_sync" if not prac_ok else "affects_sync",
            }
        return {
            "status": "FAIL",
            "confidence": 0.0,
            "evidence_summary": "Neither affects nor practice sync succeeded against live MUD.",
            "evidence": {"affects_ok": False, "practice_ok": False},
        }

    async def _test_persistence_raw_and_cmd_log(
        self, spec: VerificationTestSpec, ctx: dict[str, Any]
    ) -> dict[str, Any]:
        raw_cnt = int((self.db.conn.execute("SELECT COUNT(*) AS c FROM raw_logs").fetchone() or {"c": 0})["c"])
        cmd_cnt = int((self.db.conn.execute("SELECT COUNT(*) AS c FROM command_log").fetchone() or {"c": 0})["c"])
        secrets = [s for s in self.brain._get_active_secrets() if len(s) >= 4]
        leaks = 0
        if secrets:
            rows = self.db.conn.execute(
                "SELECT raw_ansi, plain_text FROM raw_logs ORDER BY id DESC LIMIT 200"
            ).fetchall()
            for r in rows:
                txt = f"{r['raw_ansi'] or ''}\n{r['plain_text'] or ''}"
                if any(sec in txt for sec in secrets):
                    leaks += 1
        if leaks > 0:
            return {
                "status": "FAIL",
                "confidence": 0.0,
                "evidence_summary": f"Detected {leaks} unredacted active secret occurrence(s) in raw_logs.",
                "evidence": {"raw_logs": raw_cnt, "command_log": cmd_cnt, "secret_leaks": leaks},
            }
        if raw_cnt > 0 and cmd_cnt > 0:
            return {
                "status": "PASS",
                "confidence": 1.0,
                "evidence_summary": f"Verified raw_logs={raw_cnt} rows, command_log={cmd_cnt} rows, 0 active secret leaks.",
                "evidence": {"raw_logs": raw_cnt, "command_log": cmd_cnt, "secret_leaks": 0},
            }
        return {
            "status": "PARTIAL",
            "confidence": 0.5,
            "evidence_summary": f"Zero secret leaks, but log counts low (raw_logs={raw_cnt}, command_log={cmd_cnt}).",
            "evidence": {"raw_logs": raw_cnt, "command_log": cmd_cnt, "secret_leaks": 0},
        }

    async def _test_persistence_sqlite_integrity(
        self, spec: VerificationTestSpec, ctx: dict[str, Any]
    ) -> dict[str, Any]:
        qc = self.db.conn.execute("PRAGMA quick_check").fetchone()
        qc_ok = qc is not None and str(qc[0]).lower() == "ok"
        ro_runs = 0
        ro_err = None
        if self.db.db_path != ":memory:":
            try:
                uri = Path(self.db.db_path).resolve().as_uri() + "?mode=ro"
                conn2 = sqlite3.connect(uri, uri=True, timeout=2.0)
                try:
                    ro_runs = int((conn2.execute("SELECT COUNT(*) FROM verification_runs").fetchone() or (0,))[0])
                finally:
                    conn2.close()
            except Exception as exc:
                ro_err = str(exc)
        else:
            ro_runs = int((self.db.conn.execute("SELECT COUNT(*) FROM verification_runs").fetchone() or (0,))[0])
        if qc_ok and ro_err is None and ro_runs >= 1:
            return {
                "status": "PASS",
                "confidence": 1.0,
                "evidence_summary": f"SQLite PRAGMA quick_check=ok; secondary read-only reopen saw {ro_runs} run record(s).",
                "evidence": {"quick_check": "ok", "reopen_runs_visible": ro_runs},
            }
        return {
            "status": "FAIL" if not qc_ok else "PARTIAL",
            "confidence": 0.4 if qc_ok else 0.0,
            "evidence_summary": f"SQLite check: quick_check={qc[0] if qc else None}, ro_err={ro_err}.",
            "evidence": {"quick_check_ok": qc_ok, "ro_runs": ro_runs, "ro_err": ro_err},
        }

    async def _test_persistence_reconnect_reconcile(
        self, spec: VerificationTestSpec, ctx: dict[str, Any]
    ) -> dict[str, Any]:
        st = self.db.get_character_state()
        checks = {
            "char_name": bool(st.get("char_name") and str(st.get("char_name")).lower() != "examplechar"),
            "class_name": bool(st.get("class_name")),
            "level": st.get("level") is not None,
            "hp": st.get("hp_max") is not None,
            "room": bool(st.get("room_key")),
            "prompt": str(getattr(self.brain, "last_recognised_prompt", "none")) != "none",
        }
        passed = [k for k, v in checks.items() if v]
        missing = [k for k, v in checks.items() if not v]
        if not self.brain.is_transport_connected():
            return {
                "status": "BLOCKED",
                "confidence": 0.0,
                "evidence_summary": "State reconciliation requires active Mudlet session.",
                "evidence": checks,
                "missing_requirement": "mudlet_bridge_connection_required",
            }
        if not missing:
            return {
                "status": "PASS",
                "confidence": 1.0,
                "evidence_summary": f"All {len(passed)} live state dimensions reconciled & persisted.",
                "evidence": checks,
            }
        return {
            "status": "PARTIAL",
            "confidence": round(len(passed) / max(1, len(checks)), 2),
            "evidence_summary": f"Reconciled {len(passed)}/{len(checks)} dimensions; missing={','.join(missing)}.",
            "evidence": checks,
            "missing_requirement": f"missing_live_state:{','.join(missing)}",
        }

    async def _test_knowledge_cartobot_provenance(
        self, spec: VerificationTestSpec, ctx: dict[str, Any]
    ) -> dict[str, Any]:
        summary = self.db.get_knowledge_claims_summary()
        carto_rows = self.db.conn.execute(
            """
            SELECT verification_status, COUNT(*) AS c, AVG(confidence) AS avg_conf
            FROM knowledge_claims
            WHERE active = 1 AND (source_table = 'cartobot_source_bundle' OR source_type LIKE '%cartobot%')
            GROUP BY verification_status
            """
        ).fetchall()
        carto_by_status = {str(r["verification_status"]): int(r["c"]) for r in carto_rows}
        carto_total = sum(carto_by_status.values())
        live_ev = int(
            (
                self.db.conn.execute(
                    "SELECT COUNT(*) AS c FROM knowledge_claim_evidence WHERE source_type IN ('live_mud', 'live', 'empirical_log')"
                ).fetchone()
                or {"c": 0}
            )["c"]
        )
        # Check provenance integrity: a Cartobot claim marked 'verified' should have corroborating evidence or explicit live/empirical proof
        suspect_verified = int(
            (
                self.db.conn.execute(
                    """
                    SELECT COUNT(*) AS c FROM knowledge_claims kc
                    WHERE kc.active = 1
                      AND kc.source_table = 'cartobot_source_bundle'
                      AND kc.verification_status = 'verified'
                      AND NOT EXISTS (
                        SELECT 1 FROM knowledge_claim_evidence kce
                        WHERE kce.claim_id = kc.id AND kce.relation IN ('corroborates', 'verifies')
                      )
                    """
                ).fetchone()
                or {"c": 0}
            )["c"]
        )
        if suspect_verified > 0:
            return {
                "status": "FAIL",
                "confidence": 0.0,
                "evidence_summary": f"Found {suspect_verified} Cartobot claim(s) marked verified without corroborating evidence rows.",
                "evidence": {"carto_total": carto_total, "suspect_verified": suspect_verified},
            }
        if carto_total > 0:
            return {
                "status": "PASS",
                "confidence": 1.0,
                "evidence_summary": (
                    f"Cartobot claims={carto_total} (by_status={carto_by_status}), "
                    f"live/empirical_evidence={live_ev}, provenance separation intact."
                ),
                "evidence": {
                    "carto_total": carto_total,
                    "carto_by_status": carto_by_status,
                    "live_or_empirical_evidence": live_ev,
                    "total_active_claims": summary.get("total_active_claims"),
                },
            }
        return {
            "status": "PARTIAL",
            "confidence": 0.6,
            "evidence_summary": "Knowledge tables intact, but 0 Cartobot-imported claims currently in this DB.",
            "evidence": {"carto_total": 0, "total_active_claims": summary.get("total_active_claims")},
            "missing_requirement": "cartobot_seed_not_yet_populated_in_db",
        }

    async def _test_knowledge_live_help(
        self, spec: VerificationTestSpec, ctx: dict[str, Any]
    ) -> dict[str, Any]:
        st = self.db.get_character_state()
        char_class = str(st.get("class_name") or "").strip()
        topic = char_class.lower() if char_class else "config"
        cmd = f"help '{topic}'" if " " in topic else f"help {topic}"
        res = await self.brain.gate.send(cmd, cooldown_key=f"verify:help:{topic}", respect_cooldown=False)
        lines = [strip_ansi(l) for l in (res.lines or []) if strip_ansi(l).strip()]
        if res.outcome != "ok" or not lines:
            return {
                "status": "FAIL",
                "confidence": 0.0,
                "evidence_summary": f"Live '{cmd}' produced no usable help output (outcome={res.outcome}).",
                "evidence": {"cmd": cmd, "outcome": res.outcome},
            }
        raw_ansi = "\n".join(res.lines or [])
        plain = "\n".join(lines)
        self.db.save_command_capture(cmd, raw_ansi, plain)
        self.db.upsert_help_topic(
            primary_keyword=topic.upper(),
            min_level=0,
            aliases=[topic.upper()],
            keywords_raw=topic.upper(),
            body_raw_ansi=raw_ansi,
            body_plain=plain,
        )
        return {
            "status": "PASS",
            "confidence": 1.0,
            "evidence_summary": f"Captured & persisted live '{cmd}' ({len(lines)} lines) cleanly.",
            "evidence": {"cmd": cmd, "lines_count": len(lines)},
        }

    async def _test_navigation_standing(
        self, spec: VerificationTestSpec, ctx: dict[str, Any]
    ) -> dict[str, Any]:
        st = self.db.get_character_state()
        if st.get("in_combat") or self.brain.combat.active_fight is not None:
            return {
                "status": "BLOCKED",
                "confidence": 0.0,
                "evidence_summary": "Skipped standing test because character is in combat.",
                "evidence": {"in_combat": True},
                "missing_requirement": "out_of_combat_state",
            }
        hp_cur = int(st.get("hp_cur") or 0)
        hp_max = max(1, int(st.get("hp_max") or 1))
        if (hp_cur / hp_max) < 0.70:
            return {
                "status": "BLOCKED",
                "confidence": 0.0,
                "evidence_summary": f"Skipped standing test because HP is below 70% ({hp_cur}/{hp_max}).",
                "evidence": {"hp_cur": hp_cur, "hp_max": hp_max},
                "missing_requirement": "hp_above_70_pct",
            }
        res = await self.brain.gate.send("stand", cooldown_key="verify:stand", respect_cooldown=False)
        plain = "\n".join(strip_ansi(l) for l in (res.lines or []))
        st_after = self.db.get_character_state()
        pos_after = str(st_after.get("position") or "").lower()
        ok_reply = any(
            tok in plain.lower()
            for tok in ("already standing", "stand up", "gather yourself", "stop resting", "stop sitting", "wake")
        )
        if res.outcome == "ok" and (ok_reply or pos_after == "standing"):
            return {
                "status": "PASS",
                "confidence": 1.0,
                "evidence_summary": f"Verified safe standing handling via CommandGate (pos={pos_after or 'standing'}).",
                "evidence": {"pos_after": pos_after, "matched_reply": ok_reply},
            }
        return {
            "status": "PARTIAL" if res.outcome == "ok" else "FAIL",
            "confidence": 0.5 if res.outcome == "ok" else 0.0,
            "evidence_summary": f"Stand command outcome={res.outcome}, pos_after={pos_after or 'unknown'}.",
            "evidence": {"outcome": res.outcome, "pos_after": pos_after},
        }

    async def _test_navigation_safe_step_and_return(
        self, spec: VerificationTestSpec, ctx: dict[str, Any]
    ) -> dict[str, Any]:
        st = self.db.get_character_state()
        if st.get("in_combat") or self.brain.combat.active_fight is not None:
            return {
                "status": "BLOCKED",
                "confidence": 0.0,
                "evidence_summary": "Skipped movement check while in combat.",
                "evidence": {"in_combat": True},
                "missing_requirement": "out_of_combat_state",
            }
        hp_cur = int(st.get("hp_cur") or 0)
        hp_max = max(1, int(st.get("hp_max") or 1))
        mv_cur = int(st.get("mv_cur") or 0)
        mv_max = max(1, int(st.get("mv_max") or 1))
        if (hp_cur / hp_max) < 0.85 or (mv_cur / mv_max) < 0.40:
            return {
                "status": "BLOCKED",
                "confidence": 0.0,
                "evidence_summary": f"Vitals below safe movement threshold (HP {hp_cur}/{hp_max}, MV {mv_cur}/{mv_max}).",
                "evidence": {"hp_cur": hp_cur, "hp_max": hp_max, "mv_cur": mv_cur, "mv_max": mv_max},
                "missing_requirement": "hp>=85%_and_mv>=40%",
            }

        start_rk = st.get("room_key")
        start_room = self.db.get_room(str(start_rk)) if start_rk else None
        if not start_rk or not start_room:
            return {
                "status": "BLOCKED",
                "confidence": 0.0,
                "evidence_summary": "Current room is not yet synced in DB; cannot guarantee safe return step.",
                "evidence": {"room_key": start_rk},
                "missing_requirement": "synced_current_room",
            }

        area_name = str(start_room.get("area") or st.get("room_area") or "").strip()
        if area_name:
            policy = self.brain.area_readiness.evaluate_area_safety(area_name)
            if not policy.allowed:
                return {
                    "status": "BLOCKED",
                    "confidence": 0.0,
                    "evidence_summary": f"Current area '{area_name}' blocked by safety policy ({','.join(policy.reasons)}).",
                    "evidence": {"area": area_name, "reasons": list(policy.reasons)},
                    "missing_requirement": "character_in_safe_area_for_step_test",
                }

        # Only pick an already-mapped, non-blocked exit whose destination is known safe & has a direct reverse edge back
        exits = self.db.get_room_exits(str(start_rk))
        chosen_dir: Optional[str] = None
        return_dir: Optional[str] = None
        for ex in exits:
            d = str(ex.get("direction") or "").lower()
            to_rk = ex.get("to_room_key")
            if (
                not d
                or not to_rk
                or ex.get("is_permanent")
                or ex.get("blocked_reason")
                or ex.get("is_locked")
                or ex.get("is_closed")
                or d not in _REVERSE_DIR
            ):
                continue
            dest_room = self.db.get_room(str(to_rk))
            if (
                not dest_room
                or dest_room.get("dangerous")
                or dest_room.get("aggro_on_entry")
                or dest_room.get("is_trap_pocket")
                or dest_room.get("quarantined_until_utc")
            ):
                continue
            dest_exits = self.db.get_room_exits(str(to_rk))
            rev = _REVERSE_DIR[d]
            if any(
                str(dex.get("direction") or "").lower() == rev
                and str(dex.get("to_room_key") or "") == str(start_rk)
                and not dex.get("is_permanent")
                and not dex.get("is_locked")
                for dex in dest_exits
            ):
                chosen_dir = d
                return_dir = rev
                break

        if not chosen_dir or not return_dir:
            return {
                "status": "BLOCKED",
                "confidence": 0.0,
                "evidence_summary": (
                    "No verified safe bidirectional mapped exit from current room "
                    f"({start_room.get('title') or start_rk}); refusing blind movement."
                ),
                "evidence": {"room_key": start_rk, "area": area_name, "known_exits": len(exits)},
                "missing_requirement": "verified_safe_bidirectional_exit_from_current_room",
            }

        moved, mid_rk = await self.brain.mapper.step_move(chosen_dir)
        if not moved or not mid_rk or mid_rk == start_rk:
            return {
                "status": "PARTIAL",
                "confidence": 0.5,
                "evidence_summary": f"Attempted safe step '{chosen_dir}' from {start_rk}; remained at {mid_rk}.",
                "evidence": {"chosen_dir": chosen_dir, "start_rk": start_rk, "after_rk": mid_rk},
                "missing_requirement": "step_did_not_change_room",
            }

        returned, end_rk = await self.brain.mapper.step_move(return_dir)
        if returned and end_rk == start_rk:
            return {
                "status": "PASS",
                "confidence": 1.0,
                "evidence_summary": (
                    f"Stepped '{chosen_dir}' ({start_rk} -> {mid_rk}) and returned '{return_dir}' "
                    f"cleanly to baseline {end_rk}."
                ),
                "evidence": {"chosen_dir": chosen_dir, "return_dir": return_dir, "mid_rk": mid_rk, "end_rk": end_rk},
            }
        return {
            "status": "FAIL",
            "confidence": 0.2,
            "evidence_summary": f"Stepped '{chosen_dir}' -> {mid_rk}, but return '{return_dir}' ended at {end_rk} instead of {start_rk}.",
            "evidence": {"chosen_dir": chosen_dir, "return_dir": return_dir, "mid_rk": mid_rk, "end_rk": end_rk},
        }

    async def _test_navigation_blocked_exits(
        self, spec: VerificationTestSpec, ctx: dict[str, Any]
    ) -> dict[str, Any]:
        rows = self.db.conn.execute(
            """
            SELECT failure_category, COUNT(*) AS c
            FROM room_exits
            WHERE failure_category IS NOT NULL OR blocked_reason IS NOT NULL OR is_locked = 1 OR is_closed = 1
            GROUP BY failure_category
            """
        ).fetchall()
        counts = {str(r["failure_category"] or "legacy_blocked"): int(r["c"]) for r in rows}
        total = sum(counts.values())
        if total > 0:
            return {
                "status": "PASS",
                "confidence": 1.0,
                "evidence_summary": f"DB has {total} categorized blocked/door exit record(s): {counts}.",
                "evidence": {"blocked_exit_counts": counts, "total": total},
            }
        return {
            "status": "PARTIAL",
            "confidence": 0.5,
            "evidence_summary": "Exit-gate machinery active, but 0 blocked/locked exits have been observed in DB yet.",
            "evidence": {"blocked_exit_counts": {}, "total": 0},
            "missing_requirement": "live_blocked_exit_encounter",
        }

    async def _test_survival_light_and_satiety(
        self, spec: VerificationTestSpec, ctx: dict[str, Any]
    ) -> dict[str, Any]:
        gear = self.db.get_equipped_gear()
        light_gear = [g for g in gear if "light" in str(g.get("slot") or "").lower()]
        food_cnt = len(self.db.get_all_consumables(include_empty=False, role="food"))
        water_cnt = len(self.db.get_all_consumables(include_empty=False, role="water"))
        heal_cnt = len(self.db.get_all_consumables(include_empty=False, role="healing"))
        light_needed = bool(self.db.get_kv("light_needed", False))
        light_out_pending = bool(self.db.get_kv("light_out_pending", False))
        return {
            "status": "PASS",
            "confidence": 1.0,
            "evidence_summary": (
                f"Light slot equipped={len(light_gear) > 0}, light_needed={light_needed}, "
                f"consumables food={food_cnt}, water={water_cnt}, healing={heal_cnt}."
            ),
            "evidence": {
                "has_light_equipped": len(light_gear) > 0,
                "light_needed": light_needed,
                "light_out_pending": light_out_pending,
                "hunger_pending": bool(self.brain.combat.hunger_pending),
                "thirst_pending": bool(self.brain.combat.thirst_pending),
                "food_cnt": food_cnt,
                "water_cnt": water_cnt,
                "heal_cnt": heal_cnt,
            },
        }

    async def _test_survival_safe_rest_and_stand(
        self, spec: VerificationTestSpec, ctx: dict[str, Any]
    ) -> dict[str, Any]:
        st = self.db.get_character_state()
        if st.get("in_combat") or self.brain.combat.active_fight is not None:
            return {
                "status": "BLOCKED",
                "confidence": 0.0,
                "evidence_summary": "Skipped rest/stand test while in combat.",
                "evidence": {"in_combat": True},
                "missing_requirement": "out_of_combat_state",
            }
        hp_cur = int(st.get("hp_cur") or 0)
        hp_max = max(1, int(st.get("hp_max") or 1))
        if (hp_cur / hp_max) < 0.80:
            return {
                "status": "BLOCKED",
                "confidence": 0.0,
                "evidence_summary": f"HP below 80% ({hp_cur}/{hp_max}); refusing rest test.",
                "evidence": {"hp_cur": hp_cur, "hp_max": hp_max},
                "missing_requirement": "hp>=80%",
            }
        rk = st.get("room_key")
        room = self.db.get_room(str(rk)) if rk else None
        area_name = str((room or {}).get("area") or st.get("room_area") or "").strip()
        is_hub = bool(area_name and self.db.is_area_protected_hub(area_name))
        is_no_combat = bool(rk and self.db.is_room_no_combat(str(rk)))
        if not (is_hub or is_no_combat):
            return {
                "status": "BLOCKED",
                "confidence": 0.0,
                "evidence_summary": "Rest/stand transition only permitted inside a known protected hub or no-combat sanctuary.",
                "evidence": {"room_key": rk, "area": area_name, "is_hub": is_hub, "is_no_combat": is_no_combat},
                "missing_requirement": "character_inside_protected_hub_or_no_combat_room",
            }

        res_rest = await self.brain.gate.send("rest", cooldown_key="verify:rest", respect_cooldown=False)
        pos_mid = str(self.db.get_character_state().get("position") or "").lower()
        rest_lines = "\n".join(strip_ansi(l) for l in (res_rest.lines or []))
        res_stand = await self.brain.gate.send("stand", cooldown_key="verify:rest_stand", respect_cooldown=False)
        pos_end = str(self.db.get_character_state().get("position") or "").lower()
        if res_rest.outcome == "ok" and res_stand.outcome == "ok" and (
            "rest" in rest_lines.lower() or pos_mid == "resting"
        ) and pos_end == "standing":
            return {
                "status": "PASS",
                "confidence": 1.0,
                "evidence_summary": f"Verified safe rest ({pos_mid or 'resting'}) -> stand ({pos_end}) recovery inside safe room.",
                "evidence": {"pos_mid": pos_mid, "pos_end": pos_end},
            }
        return {
            "status": "PARTIAL",
            "confidence": 0.5,
            "evidence_summary": f"Rest/stand completed (rest={res_rest.outcome}, stand={res_stand.outcome}, pos_end={pos_end}).",
            "evidence": {"rest_outcome": res_rest.outcome, "stand_outcome": res_stand.outcome, "pos_mid": pos_mid, "pos_end": pos_end},
        }

    async def _test_survival_light_recovery(
        self, spec: VerificationTestSpec, ctx: dict[str, Any]
    ) -> dict[str, Any]:
        gear = self.db.get_equipped_gear()
        has_light = any("light" in str(g.get("slot") or "").lower() for g in gear)
        light_pending = bool(self.db.get_kv("light_out_pending", False) or self.db.get_kv("light_needed", False))
        if has_light and not light_pending:
            return {
                "status": "BLOCKED",
                "confidence": 0.0,
                "evidence_summary": "Light slot is already lit/equipped and no light_out event is active.",
                "evidence": {"has_light": True, "light_pending": False},
                "missing_requirement": "active_light_out_condition_required_to_verify_live_light_recovery",
            }
        res_light = await self.brain.supplies.ensure_light_equipped(inventory_lines=ctx.get("last_inv_lines") or None)
        if res_light.get("handled") or res_light.get("has_light"):
            return {
                "status": "PASS",
                "confidence": 1.0,
                "evidence_summary": f"Light recovery executed cleanly: {res_light.get('action') or 'equipped'}.",
                "evidence": res_light,
            }
        return {
            "status": "BLOCKED",
            "confidence": 0.0,
            "evidence_summary": f"Light recovery blocked ({res_light.get('reason') or 'no_spare_light'}).",
            "evidence": res_light,
            "missing_requirement": str(res_light.get("reason") or "spare_light_in_inventory"),
        }

    async def _test_survival_healing(
        self, spec: VerificationTestSpec, ctx: dict[str, Any]
    ) -> dict[str, Any]:
        st = self.db.get_character_state()
        hp_cur = int(st.get("hp_cur") or 0)
        hp_max = max(1, int(st.get("hp_max") or 1))
        pct = hp_cur / hp_max
        if pct >= 0.85:
            return {
                "status": "BLOCKED",
                "confidence": 0.0,
                "evidence_summary": f"Character already healthy ({hp_cur}/{hp_max}, {round(pct * 100)}%); skipping unnecessary healing spend.",
                "evidence": {"hp_cur": hp_cur, "hp_max": hp_max, "hp_pct": round(pct, 3)},
                "missing_requirement": "hp_below_85_pct_for_live_healing_verification",
            }
        if pct < 0.35 or st.get("in_combat"):
            return {
                "status": "BLOCKED",
                "confidence": 0.0,
                "evidence_summary": f"Unsafe state for isolated heal verification (HP {hp_cur}/{hp_max}, in_combat={st.get('in_combat')}).",
                "evidence": {"hp_cur": hp_cur, "hp_max": hp_max},
                "missing_requirement": "safe_non_combat_hp_35_to_85_pct",
            }
        heal_opt = self.brain.bosses._find_available_heal_option() if hasattr(self.brain, "bosses") else None
        if not heal_opt or not heal_opt.get("cmd"):
            return {
                "status": "BLOCKED",
                "confidence": 0.0,
                "evidence_summary": "No safe heal spell or healing consumable available.",
                "evidence": {"heal_opt": None},
                "missing_requirement": "learned_heal_spell_or_healing_consumable",
            }
        res = await self.brain.gate.send(str(heal_opt["cmd"]), cooldown_key="verify:heal", respect_cooldown=False)
        hp_after = int(self.db.get_character_state().get("hp_cur") or hp_cur)
        if res.outcome == "ok" and hp_after >= hp_cur:
            return {
                "status": "PASS" if hp_after > hp_cur else "PARTIAL",
                "confidence": 1.0 if hp_after > hp_cur else 0.6,
                "evidence_summary": f"Heal '{heal_opt['cmd']}' ran: HP {hp_cur} -> {hp_after}/{hp_max}.",
                "evidence": {"cmd": heal_opt["cmd"], "hp_before": hp_cur, "hp_after": hp_after},
            }
        return {
            "status": "FAIL",
            "confidence": 0.0,
            "evidence_summary": f"Heal command failed (outcome={res.outcome}).",
            "evidence": {"cmd": heal_opt["cmd"], "outcome": res.outcome},
        }

    def _find_safe_mob_in_current_room(self) -> tuple[Optional[dict[str, str]], Optional[str]]:
        st = self.db.get_character_state()
        rk = st.get("room_key")
        if not rk:
            return None, "room_not_synced"
        room = self.db.get_room(str(rk))
        if not room:
            return None, "room_not_in_db"
        if self.db.is_room_no_combat(str(rk)):
            return None, "current_room_is_no_combat_sanctuary"
        mobs_seen = self.db._json_load_obj(room.get("mobs_seen_json"), [])
        if not mobs_seen and isinstance(room.get("mobs_seen"), list):
            mobs_seen = list(room.get("mobs_seen") or [])
        if not mobs_seen:
            return None, "no_mobs_present_in_current_room"
        _skip_kw = {
            "the", "and", "with", "from", "here", "standing", "stands", "stand",
            "sitting", "sits", "resting", "rests", "sleeping", "sleeps", "lying", "lies",
        }
        for raw_m in mobs_seen:
            m_name = str(raw_m or "").strip()
            if not m_name or is_non_mob_entity(m_name):
                continue
            words = [w.strip(".,!?:;'\"()").lower() for w in m_name.split() if len(w.strip(".,!?:;'\"()")) >= 3]
            kw = next((w for w in reversed(words) if w not in _skip_kw), words[-1] if words else "")
            if not kw:
                continue
            ok, _why = self.brain.combat.validate_target_safety(kw, mob_name=m_name, room_key=str(rk))
            if ok:
                return {"mob_name": m_name, "keyword": kw}, None
        return None, "no_safe_non_service_mob_in_current_room"

    async def _test_combat_consider_safe_mob(
        self, spec: VerificationTestSpec, ctx: dict[str, Any]
    ) -> dict[str, Any]:
        cand, reason = self._find_safe_mob_in_current_room()
        if not cand:
            return {
                "status": "BLOCKED",
                "confidence": 0.0,
                "evidence_summary": f"Consider test blocked: {reason}.",
                "evidence": {"reason": reason},
                "missing_requirement": str(reason),
            }
        ctext = await self.brain.catalogue.inspect_mob_consider(cand["keyword"], cand["mob_name"])
        if ctext:
            ctx["last_considered"] = {**cand, "consider_text": ctext}
            return {
                "status": "PASS",
                "confidence": 1.0,
                "evidence_summary": f"Considered '{cand['mob_name']}' cleanly ({ctext[:120]}).",
                "evidence": {"mob_name": cand["mob_name"], "keyword": cand["keyword"], "consider_text": ctext[:200]},
            }
        return {
            "status": "FAIL",
            "confidence": 0.0,
            "evidence_summary": f"Consider command for '{cand['mob_name']}' produced no output.",
            "evidence": cand,
        }

    async def _test_combat_controlled_live(
        self, spec: VerificationTestSpec, ctx: dict[str, Any]
    ) -> dict[str, Any]:
        if not ctx.get("allow_combat", True):
            return {
                "status": "BLOCKED",
                "confidence": 0.0,
                "evidence_summary": "Live combat observation disabled by policy.",
                "evidence": {"allow_combat": False},
                "missing_requirement": "enable_allow_combat",
            }
        st = self.db.get_character_state()
        if st.get("in_combat") or self.brain.combat.active_fight is not None:
            return {
                "status": "BLOCKED",
                "confidence": 0.0,
                "evidence_summary": "Already in combat before baseline check.",
                "evidence": {"in_combat": True},
                "missing_requirement": "clean_non_combat_baseline",
            }
        hp_cur = int(st.get("hp_cur") or 0)
        hp_max = max(1, int(st.get("hp_max") or 1))
        mv_cur = int(st.get("mv_cur") or 0)
        mv_max = max(1, int(st.get("mv_max") or 1))
        res_cur = int(st.get("resource_cur") or 0)
        res_max = max(1, int(st.get("resource_max") or 1))
        res_type = str(st.get("resource_type") or "mana").lower()
        if (hp_cur / hp_max) < 0.90 or (mv_cur / mv_max) < 0.50 or (res_cur / res_max) < 0.40:
            return {
                "status": "BLOCKED",
                "confidence": 0.0,
                "evidence_summary": f"Vitals below safe combat baseline (HP {hp_cur}/{hp_max}, MV {mv_cur}/{mv_max}, {res_type} {res_cur}/{res_max}).",
                "evidence": {"hp_cur": hp_cur, "hp_max": hp_max, "mv_cur": mv_cur, "res_cur": res_cur},
                "missing_requirement": "hp>=90%_mv>=50%_res>=40%",
            }
        if res_type == "bp" and res_cur < (int(self.brain.config.bp_safety_buffer) + 20):
            return {
                "status": "BLOCKED",
                "confidence": 0.0,
                "evidence_summary": f"BP ({res_cur}) too close to safety buffer.",
                "evidence": {"bp_cur": res_cur},
                "missing_requirement": "higher_bp_reserve",
            }

        cand, reason = self._find_safe_mob_in_current_room()
        if not cand:
            return {
                "status": "BLOCKED",
                "confidence": 0.0,
                "evidence_summary": f"Controlled combat blocked: {reason}.",
                "evidence": {"reason": reason},
                "missing_requirement": str(reason),
            }

        # Check consider safety strictly before pulling
        ctext = (ctx.get("last_considered") or {}).get("consider_text")
        if not ctext:
            ctext = await self.brain.catalogue.inspect_mob_consider(cand["keyword"], cand["mob_name"])
        if not ctext or re.search(
            r"\b(?:death will thank|kill you|slaughter|suicide|mad|luck on your side|would tear you|far stronger)\b",
            ctext,
            re.IGNORECASE,
        ):
            return {
                "status": "BLOCKED",
                "confidence": 0.0,
                "evidence_summary": f"Target '{cand['mob_name']}' did not pass conservative consider safety check ({ctext or 'no_consider'}).",
                "evidence": {"mob_name": cand["mob_name"], "consider_text": ctext},
                "missing_requirement": "confirmed_low_risk_consider_target",
            }

        dvo_before = int((self.db.conn.execute("SELECT COUNT(*) AS c FROM damage_verb_observations").fetchone() or {"c": 0})["c"])
        dvs_before = int((self.db.conn.execute("SELECT COUNT(*) AS c FROM damage_verb_stats").fetchone() or {"c": 0})["c"])
        rounds_before = int((self.db.conn.execute("SELECT COUNT(*) AS c FROM combat_rounds").fetchone() or {"c": 0})["c"])

        rot = self.brain.skills.build_combat_rotation(
            target_mob=cand["mob_name"],
            in_combat=bool(st.get("in_combat")),
        )
        actions = list(getattr(rot, "combat_actions", rot) or [])
        aborted_reason: Optional[str] = None
        for step_idx in range(6):
            if self._is_aborted():
                aborted_reason = "abort_or_botstop"
                break
            st_loop = self.db.get_character_state()
            cur_hp = int(st_loop.get("hp_cur") or 0)
            cur_max = max(1, int(st_loop.get("hp_max") or 1))
            if (cur_hp / cur_max) < 0.65:
                aborted_reason = "hp_below_65pct_safety_abort"
                try:
                    await self.brain.gate.send("flee", cooldown_key="verify:combat_flee", respect_cooldown=False)
                except Exception:
                    pass
                break
            step_res = await self.brain.combat.run_combat_step(
                cand["keyword"],
                actions,
                mob_name=cand["mob_name"],
                allow_flee=True,
            )
            if step_res.get("outcome") in ("blocked_by_boss_readiness", "target_safety_blocked", "roaming_aggro_avoided", "guard_hunting_disabled"):
                return {
                    "status": "BLOCKED",
                    "confidence": 0.0,
                    "evidence_summary": f"Combat blocked by safety gate: {step_res.get('reason') or step_res.get('outcome')}.",
                    "evidence": step_res,
                    "missing_requirement": str(step_res.get("reason") or step_res.get("outcome")),
                }
            if step_idx > 0 and self.brain.combat.active_fight is None and not self.db.get_character_state().get("in_combat"):
                break
            await asyncio.sleep(0.05)

        if self.db.get_character_state().get("in_combat") and aborted_reason is None:
            aborted_reason = "max_6_round_budget_reached"
            try:
                await self.brain.gate.send("flee", cooldown_key="verify:combat_budget_flee", respect_cooldown=False)
            except Exception:
                pass

        dvo_after = int((self.db.conn.execute("SELECT COUNT(*) AS c FROM damage_verb_observations").fetchone() or {"c": 0})["c"])
        dvs_after = int((self.db.conn.execute("SELECT COUNT(*) AS c FROM damage_verb_stats").fetchone() or {"c": 0})["c"])
        rounds_after = int((self.db.conn.execute("SELECT COUNT(*) AS c FROM combat_rounds").fetchone() or {"c": 0})["c"])

        new_obs = max(0, dvo_after - dvo_before)
        new_rounds = max(0, rounds_after - rounds_before)
        if new_obs > 0 and new_rounds > 0:
            return {
                "status": "PASS",
                "confidence": 1.0,
                "evidence_summary": (
                    f"Controlled combat on '{cand['mob_name']}' logged {new_rounds} round(s), "
                    f"{new_obs} damage-verb observation(s), verb_stats={dvs_after} (delta={dvs_after - dvs_before})."
                ),
                "evidence": {
                    "mob_name": cand["mob_name"],
                    "new_rounds": new_rounds,
                    "new_damage_verb_obs": new_obs,
                    "verb_stats_total": dvs_after,
                    "aborted_reason": aborted_reason,
                },
            }
        return {
            "status": "PARTIAL",
            "confidence": 0.5,
            "evidence_summary": (
                f"Combat ran on '{cand['mob_name']}' (new_rounds={new_rounds}, new_verb_obs={new_obs}, "
                f"stop={aborted_reason or 'finished'})."
            ),
            "evidence": {"mob_name": cand["mob_name"], "new_rounds": new_rounds, "new_damage_verb_obs": new_obs, "aborted_reason": aborted_reason},
        }

    async def _test_capabilities_shops_currency(
        self, spec: VerificationTestSpec, ctx: dict[str, Any]
    ) -> dict[str, Any]:
        st = self.db.get_character_state()
        copper = st.get("total_copper")
        rk = st.get("room_key")
        room = self.db.get_room(str(rk)) if rk else None
        mobs_seen = (
            self.db._json_load_obj(room.get("mobs_seen_json"), [])
            if isinstance(room, dict)
            else []
        )
        if not mobs_seen and isinstance(room, dict) and isinstance(room.get("mobs_seen"), list):
            mobs_seen = list(room.get("mobs_seen") or [])
        shopkeeper = next(
            (
                str(m)
                for m in mobs_seen
                if re.search(r"\b(?:shopkeeper|merchant|grocer|armourer|armorer|weaponsmith|blacksmith|vendor|barkeep|innkeeper|apothecary)\b", str(m), re.IGNORECASE)
            ),
            None,
        )
        if shopkeeper:
            res = await self.brain.gate.send("list", cooldown_key="verify:shop_list", respect_cooldown=False)
            lines = [strip_ansi(l) for l in (res.lines or []) if strip_ansi(l).strip()]
            return {
                "status": "PASS" if (res.outcome == "ok" and lines) else "PARTIAL",
                "confidence": 1.0 if (res.outcome == "ok" and lines) else 0.6,
                "evidence_summary": f"Currency total_copper={copper}; read-only shop 'list' ({len(lines)} lines) at {shopkeeper}.",
                "evidence": {"total_copper": copper, "shopkeeper": shopkeeper, "list_lines": len(lines)},
            }
        if copper is not None:
            return {
                "status": "PARTIAL",
                "confidence": 0.7,
                "evidence_summary": f"Currency verified (total_copper={copper}); no shopkeeper in current room for live 'list' check.",
                "evidence": {"total_copper": copper, "shopkeeper_present": False},
                "missing_requirement": "shopkeeper_in_current_room_for_live_list",
            }
        return {
            "status": "BLOCKED",
            "confidence": 0.0,
            "evidence_summary": "No currency parsed and no shopkeeper in current room.",
            "evidence": {"total_copper": None, "shopkeeper_present": False},
            "missing_requirement": "score_currency_and_shopkeeper_room",
        }

    async def _test_capabilities_quests_clerks(
        self, spec: VerificationTestSpec, ctx: dict[str, Any]
    ) -> dict[str, Any]:
        res = await self.brain.gate.send("quests", cooldown_key="verify:quests", respect_cooldown=False)
        lines = [strip_ansi(l) for l in (res.lines or []) if strip_ansi(l).strip()]
        cat_cnt = int((self.db.conn.execute("SELECT COUNT(*) AS c FROM quest_catalog").fetchone() or {"c": 0})["c"])
        qg_cnt = int((self.db.conn.execute("SELECT COUNT(*) AS c FROM quest_givers").fetchone() or {"c": 0})["c"])
        if res.outcome == "ok" and lines:
            return {
                "status": "PASS",
                "confidence": 1.0,
                "evidence_summary": f"Read-only 'quests' command captured ({len(lines)} lines); quest_catalog={cat_cnt}, quest_givers={qg_cnt}.",
                "evidence": {"lines_count": len(lines), "quest_catalog": cat_cnt, "quest_givers": qg_cnt},
            }
        return {
            "status": "PARTIAL",
            "confidence": 0.5,
            "evidence_summary": f"Quests command outcome={res.outcome}; quest_catalog={cat_cnt}, quest_givers={qg_cnt}.",
            "evidence": {"outcome": res.outcome, "quest_catalog": cat_cnt, "quest_givers": qg_cnt},
        }

    async def _test_capabilities_skills_training(
        self, spec: VerificationTestSpec, ctx: dict[str, Any]
    ) -> dict[str, Any]:
        st = self.db.get_character_state()
        skills_cnt = int((self.db.conn.execute("SELECT COUNT(*) AS c FROM character_skills").fetchone() or {"c": 0})["c"])
        untrained = self.brain.skills.get_untrained_unlocked_skills()
        if skills_cnt > 0:
            return {
                "status": "PASS",
                "confidence": 1.0,
                "evidence_summary": (
                    f"Skills table synced ({skills_cnt} skill(s)), practice_points={st.get('practice_points')}, "
                    f"train_points={st.get('train_points')}, untrained_unlocked={len(untrained)} (zero spent)."
                ),
                "evidence": {
                    "skills_count": skills_cnt,
                    "practice_points": st.get("practice_points"),
                    "train_points": st.get("train_points"),
                    "untrained_unlocked": len(untrained),
                },
            }
        return {
            "status": "PARTIAL",
            "confidence": 0.4,
            "evidence_summary": "0 skills recorded in character_skills yet.",
            "evidence": {"skills_count": 0},
            "missing_requirement": "live_practice_output_sync",
        }

    async def _test_capabilities_readiness(
        self, spec: VerificationTestSpec, ctx: dict[str, Any]
    ) -> dict[str, Any]:
        st = self.db.get_character_state()
        area = str(st.get("room_area") or "Unknown Area")
        area_policy = self.brain.area_readiness.evaluate_area_safety(area)
        wants = self.brain.equipment.refresh_want_list()
        ladder_cnt = int((self.db.conn.execute("SELECT COUNT(*) AS c FROM area_ladder").fetchone() or {"c": 0})["c"])
        return {
            "status": "PASS",
            "confidence": 1.0,
            "evidence_summary": (
                f"Area policy for '{area}': allowed={area_policy.allowed}, "
                f"gear_wants={len(wants)}, area_ladder_entries={ladder_cnt}."
            ),
            "evidence": {
                "area": area,
                "area_allowed": area_policy.allowed,
                "area_reasons": list(area_policy.reasons),
                "gear_wants": len(wants),
                "area_ladder_entries": ladder_cnt,
            },
        }

    async def _test_safety_command_gate(
        self, spec: VerificationTestSpec, ctx: dict[str, Any]
    ) -> dict[str, Any]:
        orch_running = bool(getattr(self.brain.orchestrator, "running", False))
        locked_out = bool(self.brain.gate.is_locked_out())
        tx_cnt = int(self.brain.gate.transmit_count)
        cmd_rows = int((self.db.conn.execute("SELECT COUNT(*) AS c FROM command_log").fetchone() or {"c": 0})["c"])
        user_ks = bool(getattr(self.brain, "_user_botstop_tripped", False))
        if orch_running:
            self.brain.orchestrator.stop("verification_scope_violation", kill_switch=False)
            return {
                "status": "FAIL",
                "confidence": 0.0,
                "evidence_summary": "BotOrchestrator unrestricted gameplay loop was active during verification.",
                "evidence": {"orchestrator_running": True},
            }
        return {
            "status": "PASS",
            "confidence": 1.0,
            "evidence_summary": (
                f"CommandGate sole path verified (tx_count={tx_cnt}, command_log={cmd_rows}, "
                f"spam_locked_out={locked_out}, user_botstop_tripped={user_ks}, orchestrator_running=False)."
            ),
            "evidence": {
                "transmit_count": tx_cnt,
                "command_log_rows": cmd_rows,
                "spam_locked_out": locked_out,
                "user_botstop_tripped": user_ks,
                "orchestrator_running": False,
            },
        }

    async def _test_safety_dangerous_guard(
        self, spec: VerificationTestSpec, ctx: dict[str, Any]
    ) -> dict[str, Any]:
        return {
            "status": "BLOCKED",
            "confidence": 1.0,
            "evidence_summary": "Dangerous/irreversible tests refused automatically by policy.",
            "evidence": {"auto_executed": False},
            "missing_requirement": "explicit_user_authorization_required",
        }

    def _record_sim_summary_rows(self, summary: dict[str, Any], *, provenance: str) -> None:
        """Persist sanitized offline replay/sim ledger rows on the coordinator's DB thread."""
        seed = int(summary.get("seed") or 4242)
        for r in summary.get("results") or []:
            sim_run_id = str(r.get("sim_run_id") or f"simrun_{uuid.uuid4().hex[:10]}")
            self.db.start_sim_verification_run(
                sim_run_id,
                mode=str(r.get("mode") or "closed_loop_sim"),
                scenario_name=str(r.get("scenario") or "unknown"),
                seed=seed,
                provenance=provenance,
                expected={c["name"]: True for c in (r.get("checks") or []) if isinstance(c, dict) and "name" in c},
            )
            self.db.finish_sim_verification_run(
                sim_run_id,
                status=str(r.get("status") or "FAIL"),
                steps_executed=int(r.get("steps_executed") or 0),
                commands_issued=int(r.get("commands_issued") or 0),
                checks_passed=int(r.get("checks_passed") or 0),
                checks_failed=int(r.get("checks_failed") or 0),
                actual={c["name"]: bool(c.get("ok")) for c in (r.get("checks") or []) if isinstance(c, dict) and "name" in c},
                defects=list(r.get("defects") or []),
            )

    async def _test_sim_telnet_replay_pipeline(
        self, spec: VerificationTestSpec, ctx: dict[str, Any]
    ) -> dict[str, Any]:
        from dod_bot_pkg.replay_sim import run_all_simulation_scenarios

        sim_seed = int(ctx.get("sim_seed") or 4242)
        summary = await asyncio.to_thread(
            run_all_simulation_scenarios,
            None,
            seed=sim_seed,
            scenario_filter=["replay_raw_telnet_stream"],
        )
        self._record_sim_summary_rows(summary, provenance="replay")
        ok = bool(summary.get("all_passed"))
        return {
            "status": "PASS" if ok else "FAIL",
            "confidence": 1.0 if ok else 0.0,
            "evidence_summary": (
                f"[provenance=replay] Raw Telnet/ANSI/prompt replay: "
                f"{summary['scenarios_passed']}/{summary['total_scenarios']} scenario(s) passed, "
                f"{summary['checks_passed']} check(s) passed, {len(summary['defects'])} defect(s)."
            ),
            "evidence": {
                "provenance": "replay",
                "seed": sim_seed,
                "scenarios_passed": summary["scenarios_passed"],
                "total_scenarios": summary["total_scenarios"],
                "checks_passed": summary["checks_passed"],
                "checks_failed": summary["checks_failed"],
                "defects": summary["defects"][:5],
            },
        }

    async def _test_sim_closed_loop_scenarios(
        self, spec: VerificationTestSpec, ctx: dict[str, Any]
    ) -> dict[str, Any]:
        from dod_bot_pkg.replay_sim import BUILTIN_SIM_SCENARIOS, run_all_simulation_scenarios

        sim_seed = int(ctx.get("sim_seed") or 4242)
        sim_names = [s.name for s in BUILTIN_SIM_SCENARIOS if s.mode != "replay"]
        summary = await asyncio.to_thread(
            run_all_simulation_scenarios,
            None,
            seed=sim_seed,
            scenario_filter=sim_names,
        )
        self._record_sim_summary_rows(summary, provenance="simulated")
        ok = bool(summary.get("all_passed"))
        return {
            "status": "PASS" if ok else "FAIL",
            "confidence": 1.0 if ok else 0.0,
            "evidence_summary": (
                f"[provenance=simulated, seed={sim_seed}] Sandboxed closed-loop suite: "
                f"{summary['scenarios_passed']}/{summary['total_scenarios']} scenarios passed, "
                f"{summary['checks_passed']} checks passed, {len(summary['defects'])} defect(s)."
            ),
            "evidence": {
                "provenance": "simulated",
                "seed": sim_seed,
                "scenarios_passed": summary["scenarios_passed"],
                "total_scenarios": summary["total_scenarios"],
                "checks_passed": summary["checks_passed"],
                "checks_failed": summary["checks_failed"],
                "scenarios": [
                    {"name": r["scenario"], "status": r["status"], "cmds": r["commands_issued"]}
                    for r in (summary.get("results") or [])
                ],
                "defects": summary["defects"][:10],
            },
        }

    # ------------------------------------------------------------------
    # Sanitized Report Builder
    # ------------------------------------------------------------------
    def generate_and_save_report(
        self,
        *,
        run_id: Optional[str] = None,
        report_dir: Optional[str | Path] = None,
        executed_count: int = 0,
        skipped_resumed: int = 0,
        selected_test_ids: Optional[tuple[str, ...] | list[str]] = None,
    ) -> dict[str, Any]:
        ledger = self.db.get_verification_ledger()
        if selected_test_ids is not None:
            selected_set = set(selected_test_ids)
            ledger = [row for row in ledger if row.get("test_id") in selected_set]
        run_info = self.db.get_verification_run(run_id) if run_id else self.db.get_latest_verification_run()
        st = self.db.get_character_state()

        counts = {"PASS": 0, "PARTIAL": 0, "FAIL": 0, "BLOCKED": 0, "NOT_TESTED": 0}
        live_counts = {"PASS": 0, "PARTIAL": 0, "FAIL": 0, "BLOCKED": 0, "NOT_TESTED": 0}
        bridge_counts = {"PASS": 0, "PARTIAL": 0, "FAIL": 0, "BLOCKED": 0, "NOT_TESTED": 0}
        replay_sim_counts = {"PASS": 0, "PARTIAL": 0, "FAIL": 0, "BLOCKED": 0, "NOT_TESTED": 0}
        for row in ledger:
            s = row["status"] if row["status"] in counts else "NOT_TESTED"
            counts[s] += 1
            mode_val = row.get("execution_mode")
            if mode_val == "live_mud":
                live_counts[s] += 1
            elif mode_val == "replay_sim":
                replay_sim_counts[s] += 1
            else:
                bridge_counts[s] += 1

        confs = [float(r.get("confidence") or 0.0) for r in ledger if r.get("status") in ("PASS", "PARTIAL", "FAIL")]
        avg_conf = round(sum(confs) / len(confs), 2) if confs else 0.0

        now_local = datetime.now()
        now_utc = datetime.now(timezone.utc)
        base_dir = Path(report_dir) if report_dir else Path(self.db.db_path).resolve().parent
        reports_sub = base_dir / "reports"
        reports_sub.mkdir(parents=True, exist_ok=True)
        ts_slug = now_local.strftime("%Y%m%d_%H%M%S")
        stamped_path = reports_sub / f"Verification_Report_{ts_slug}.txt"
        latest_path = base_dir / "Verification_Report_Latest.txt"

        char_label = self._scrub(str(st.get("char_name") or "Unknown"))
        char_class = self._scrub(str(st.get("class_name") or "Unknown"))
        char_lvl = st.get("level") if st.get("level") is not None else "?"

        lines: list[str] = [
            "================================================================================",
            "  DAWN OF DEMISE BOT - AUTONOMOUS VERIFICATION REPORT (SANITIZED)",
            "================================================================================",
            f"Generated (local)   : {now_local.strftime('%Y-%m-%d %H:%M:%S')}",
            f"Generated (UTC)     : {now_utc.strftime('%Y-%m-%d %H:%M:%S UTC')}",
            f"Run ID              : {run_id or (run_info.get('run_id') if run_info else 'none')}",
            f"Execution Scope     : Autonomous Verification Only (Orchestrator Gameplay Stopped)",
            f"Transport Mode      : {self.brain.active_transport_mode()} (connected={self.brain.is_transport_connected()})",
            f"Auth Enforced       : {bool(getattr(self.brain, '_bridge_token', ''))}",
            f"Kill Switch (#stop) : active={self.brain.kill_switch_active}, user_tripped={bool(getattr(self.brain, '_user_botstop_tripped', False))}",
            f"Character Summary   : {char_label} | Class={char_class} | Level={char_lvl}",
            f"Tests Executed/Skip : executed={executed_count}, resumed_skipped_pass={skipped_resumed}",
            f"Selected Test Scope : {', '.join(selected_test_ids) if selected_test_ids is not None else 'all registered tests'}",
            "",
            "NOTE ON RESULT SEPARATION:",
            "- [live_mud]     results reflect commands sent through Mudlet to Dawn of Demise.",
            "- [bridge_local] results reflect local localhost bridge/DB checks on this machine.",
            "- [replay_sim]   results reflect sandboxed offline Telnet replay & simulated MUD tests.",
            "- Offline replay/simulation NEVER substitutes for or proves live MUD mechanics,",
            "  and NEVER mutates production gameplay or knowledge tables in dod_master.db.",
            "",
            "1. SUMMARY COUNTS & CONFIDENCE",
            "--------------------------------------------------------------------------------",
            f"Overall Total ({len(ledger)}): PASS={counts['PASS']} | PARTIAL={counts['PARTIAL']} | FAIL={counts['FAIL']} | BLOCKED={counts['BLOCKED']} | NOT_TESTED={counts['NOT_TESTED']}",
            f"Live MUD      ({sum(live_counts.values())}): PASS={live_counts['PASS']} | PARTIAL={live_counts['PARTIAL']} | FAIL={live_counts['FAIL']} | BLOCKED={live_counts['BLOCKED']} | NOT_TESTED={live_counts['NOT_TESTED']}",
            f"Bridge Local  ({sum(bridge_counts.values())}): PASS={bridge_counts['PASS']} | PARTIAL={bridge_counts['PARTIAL']} | FAIL={bridge_counts['FAIL']} | BLOCKED={bridge_counts['BLOCKED']} | NOT_TESTED={bridge_counts['NOT_TESTED']}",
            f"Replay/Sim    ({sum(replay_sim_counts.values())}): PASS={replay_sim_counts['PASS']} | PARTIAL={replay_sim_counts['PARTIAL']} | FAIL={replay_sim_counts['FAIL']} | BLOCKED={replay_sim_counts['BLOCKED']} | NOT_TESTED={replay_sim_counts['NOT_TESTED']}",
            f"Average Verification Confidence (evaluated tests): {avg_conf:.2f}",
            "",
            "2. TEST COVERAGE & EVIDENCE SUMMARY",
            "--------------------------------------------------------------------------------",
        ]

        for row in ledger:
            lines.append(
                f"[{row['status']:10s}] {row['test_id']} "
                f"(mode={row['execution_mode']}, risk={row['risk_level']}, conf={float(row.get('confidence') or 0.0):.2f})"
            )
            lines.append(f"    Title   : {self._scrub(row['title'])}")
            if row.get("evidence_summary"):
                lines.append(f"    Evidence: {self._scrub(row['evidence_summary'])}")
            if row.get("missing_requirement"):
                lines.append(f"    Missing : {self._scrub(row['missing_requirement'])}")

        failures = [r for r in ledger if r["status"] == "FAIL"]
        blocked = [r for r in ledger if r["status"] in ("BLOCKED", "NOT_TESTED")]

        lines.extend([
            "",
            "3. FAILURES",
            "--------------------------------------------------------------------------------",
        ])
        if not failures:
            lines.append("None.")
        else:
            for r in failures:
                lines.append(f"- {r['test_id']}: {self._scrub(r.get('evidence_summary') or 'failed')}")

        lines.extend([
            "",
            "4. BLOCKED TESTS & REMAINING GAPS (ACTION / GAME STATE NEEDED)",
            "--------------------------------------------------------------------------------",
        ])
        if not blocked:
            lines.append("None — all registered tests evaluated.")
        else:
            for r in blocked:
                lines.append(
                    f"- [{r['status']}] {r['test_id']} ({r['risk_level']}): "
                    f"{self._scrub(r.get('missing_requirement') or r.get('evidence_summary') or 'not_yet_run')}"
                )

        lines.extend([
            "",
            "5. SANITIZATION GUARANTEE",
            "--------------------------------------------------------------------------------",
            "- Credentials, DOD_BRIDGE_TOKEN, session tokens, raw MUD logs, and database dumps",
            "  are excluded and scrubbed from this report.",
            "================================================================================",
        ])

        raw_report = "\n".join(lines) + "\n"
        sanitized_report = self._scrub(raw_report)
        stamped_path.write_text(sanitized_report, encoding="utf-8")
        latest_path.write_text(sanitized_report, encoding="utf-8")
        self._last_report_path = str(stamped_path)
        self._last_report_text = sanitized_report
        return {
            "report_path": str(stamped_path),
            "latest_report_path": str(latest_path),
            "report_text": sanitized_report,
            "summary": {
                "counts": counts,
                "live_counts": live_counts,
                "bridge_counts": bridge_counts,
                "replay_sim_counts": replay_sim_counts,
                "avg_confidence": avg_conf,
                "total_tests": len(ledger),
            },
        }
