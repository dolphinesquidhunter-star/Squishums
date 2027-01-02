"""Live-data intelligence, causal decision tracing, semantic anti-loop, and autonomous diagnosis.

Production runtime integration layer for Dawn of Demise (`dod_bot_pkg/`):
- Observes raw incoming Telnet bytes/lines exactly once (preserving ordering, partial messages,
  prompts, timing, and pre/post character/room state snapshots without duplicate parsing or
  duplicate state mutation).
- Records end-to-end decision traces linking originating objective, planner decision, relevant
  state, active Python modules/methods, selected command, CommandGate result, and MUD response.
- Evaluates semantic command redundancy (including `where` and other info queries, repeated failed
  movements, unchanged-state actions, and recurring/stalled objectives) using command-class state
  fingerprints that are immune to HP/mana/time prompt drift.
- Diagnoses failures and recurring defects autonomously, reconstructs causal decision chains, and
  maps root causes to existing authoritative modules/symbols with recurrence tracking across restarts.
- Governs safe, authorized remediation proposals: refuses modifications while affected execution
  paths are active, protects core safety modules/guards (`CommandGate`, `#botstop`, auth, kill-switch),
  creates backups, compiles syntax with automatic rollback on error, requires restart, and enforces
  strict provenance separation so offline simulation or replay can NEVER be recorded as `live_verified`.
"""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import logging
import py_compile
import re
import shutil
import time
import uuid
from collections import deque
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterator, Optional

from dod_bot_pkg.config import scrub_log_text
from dod_bot_pkg.db import (
    BotDatabase,
    LIVE_DIAG_EVIDENCE_SOURCES,
    LIVE_DIAG_PROVENANCES,
    LIVE_EVIDENCE_SOURCES,
)
from dod_bot_pkg.parser import strip_ansi
from dod_bot_pkg.telnet_client import TelnetLineClient

logger = logging.getLogger("dod_live_intel")

# Semantic query command families whose return values do NOT change on HP/mana/time regen ticks
INFO_QUERY_POLICIES: dict[str, dict[str, Any]] = {
    "where": {"family": "where", "ttl_sec": 45.0, "room_change_ttl_sec": 15.0, "max_unchanged": 1},
    "look": {"family": "look", "ttl_sec": 15.0, "room_change_ttl_sec": 0.0, "max_unchanged": 2},
    "l": {"family": "look", "ttl_sec": 15.0, "room_change_ttl_sec": 0.0, "max_unchanged": 2},
    "exits": {"family": "look", "ttl_sec": 15.0, "room_change_ttl_sec": 0.0, "max_unchanged": 2},
    "score": {"family": "score", "ttl_sec": 30.0, "room_change_ttl_sec": 30.0, "max_unchanged": 2},
    "affects": {"family": "affects", "ttl_sec": 30.0, "room_change_ttl_sec": 30.0, "max_unchanged": 2},
    "affected": {"family": "affects", "ttl_sec": 30.0, "room_change_ttl_sec": 30.0, "max_unchanged": 2},
    "inventory": {"family": "inventory", "ttl_sec": 25.0, "room_change_ttl_sec": 25.0, "max_unchanged": 2},
    "inv": {"family": "inventory", "ttl_sec": 25.0, "room_change_ttl_sec": 25.0, "max_unchanged": 2},
    "i": {"family": "inventory", "ttl_sec": 25.0, "room_change_ttl_sec": 25.0, "max_unchanged": 2},
    "equipment": {"family": "equipment", "ttl_sec": 25.0, "room_change_ttl_sec": 25.0, "max_unchanged": 2},
    "eq": {"family": "equipment", "ttl_sec": 25.0, "room_change_ttl_sec": 25.0, "max_unchanged": 2},
    "who": {"family": "who", "ttl_sec": 45.0, "room_change_ttl_sec": 45.0, "max_unchanged": 1},
    "time": {"family": "time", "ttl_sec": 45.0, "room_change_ttl_sec": 45.0, "max_unchanged": 1},
    "weather": {"family": "weather", "ttl_sec": 45.0, "room_change_ttl_sec": 45.0, "max_unchanged": 1},
    "consider": {"family": "consider", "ttl_sec": 60.0, "room_change_ttl_sec": 0.0, "max_unchanged": 1},
}

# Safety-critical commands that semantic redundancy suppression must NEVER block
SAFETY_EXEMPT_PREFIXES: tuple[str, ...] = (
    "flee",
    "recall",
    "myrlith",
    "wake",
    "stand",
    "quaff",
    "recite",
    "eat",
    "drink",
    "feed",
    "bite",
    "quit",
)

DIRECTION_VERBS: frozenset[str] = frozenset(
    {
        "n", "north", "s", "south", "e", "east", "w", "west",
        "u", "up", "d", "down", "ne", "northeast", "nw", "northwest",
        "se", "southeast", "sw", "southwest",
    }
)

INVENTORY_MUTATING_VERBS: frozenset[str] = frozenset(
    {
        "eat", "drink", "quaff", "recite", "get", "take", "drop", "put",
        "wear", "wield", "hold", "remove", "rem", "buy", "sell", "fill",
        "empty", "sacrifice", "sac", "give", "brandish", "zap",
    }
)

# Files and core safety tokens that automated remediation may never weaken or overwrite
PROTECTED_SAFETY_FILES: frozenset[str] = frozenset(
    {
        "command_gate.py",
        "login.py",
        "live_intelligence.py",
    }
)

PROTECTED_SAFETY_TOKENS: tuple[str, ...] = (
    "#botstop",
    "kill_switch_active",
    "_is_bridge_token_valid",
    "SpamLockoutError",
    "MAX_SAME_FINGERPRINT_IN_WINDOW",
    "engage_botstop",
)

_EXITS_RE = re.compile(r"^\[?\s*Exits:\s*(.*?)\]?\s*$", re.IGNORECASE)
_INAPPROPRIATE_TARGET_RE = re.compile(
    r"(?:they aren't here|they're not here|nobody here|kill whom|cast the spell on whom|"
    r"do that to whom|you see nothing like that here|can't fight in this sanctuary|"
    r"no fighting here|not in a safe|magical force|powerful force|"
    r"you can't attack (?:a player|yourself))",
    re.IGNORECASE,
)
_UNSAFE_AREA_RE = re.compile(
    r"(?:you must be level|too dangerous|you are hurt far too bad|turns you back|"
    r"only members|are not allowed)",
    re.IGNORECASE,
)
_MOB_EVENT_RE = re.compile(
    r"(?:\bis dead!!\b|\bhits the ground\b|\barrives\b|\bhas arrived\b|\bleaves\b|\bappears\b|\bsummons\b)",
    re.IGNORECASE,
)
_AFFECT_EVENT_RE = re.compile(
    r"(?:\bwears off\b|\byou feel\b|\bsurrounded by\b|\bglows\b|\bshimmers\b|\bfades\b)",
    re.IGNORECASE,
)

TASK_MODULE_HINTS: dict[str, tuple[str, str]] = {
    "combat": ("dod_bot_pkg/combat.py", "CombatEngine.run_combat_step"),
    "hunt": ("dod_bot_pkg/hunting.py", "HuntingManager.plan_hunt_step"),
    "hunting": ("dod_bot_pkg/hunting.py", "HuntingManager.plan_hunt_step"),
    "discover_mob": ("dod_bot_pkg/hunting.py", "HuntingManager.query_where_targets"),
    "explore": ("dod_bot_pkg/mapper.py", "WorldMapper.explore_step"),
    "crawl": ("dod_bot_pkg/crawler.py", "MasterCrawler.step"),
    "survival": ("dod_bot_pkg/survival.py", "SurvivalPlanner.plan_recovery"),
    "rest": ("dod_bot_pkg/survival.py", "SurvivalPlanner.plan_recovery"),
    "heal": ("dod_bot_pkg/survival.py", "SurvivalPlanner.plan_recovery"),
    "blood": ("dod_bot_pkg/blood.py", "BloodManager.manage_blood"),
    "corpse": ("dod_bot_pkg/survival.py", "SurvivalPlanner.recover_corpse"),
    "quest": ("dod_bot_pkg/quests.py", "QuestManager.step"),
    "equipment": ("dod_bot_pkg/equipment.py", "EquipmentManager.manage_carry_and_weight"),
    "supplies": ("dod_bot_pkg/supplies.py", "SuppliesManager.restock"),
    "skills": ("dod_bot_pkg/skills.py", "SkillsManager.train_or_practice"),
    "train": ("dod_bot_pkg/skills.py", "SkillsManager.train_or_practice"),
    "practice": ("dod_bot_pkg/skills.py", "SkillsManager.train_or_practice"),
    "boss": ("dod_bot_pkg/bosses.py", "BossManager.attempt_boss"),
    "catalogue": ("dod_bot_pkg/catalogue.py", "CatalogueManager.step"),
    "bootstrap": ("dod_bot_pkg/bootstrap.py", "BootstrapManager.step"),
    "ladder": ("dod_bot_pkg/ladder.py", "AreaLadderManager.evaluate_progression"),
    "knat_survey": ("dod_bot_pkg/knat_survey.py", "KnatSurveyManager.step"),
    "recovery": ("dod_bot_pkg/orchestrator.py", "BotOrchestrator._run_no_task_recovery"),
}

ALTERNATIVE_ACTIONS: dict[str, str] = {
    "repeated_where": "reuse_cached_area_and_advance_unvisited_exit",
    "repeated_command": "skip_redundant_command_and_replan",
    "invalid_movement": "mark_exit_blocked_and_reroute_bfs",
    "inappropriate_target": "mark_target_absent_or_safe_and_select_next_target",
    "unsafe_area": "retreat_to_recall_and_select_safer_ladder_zone",
    "incorrect_state_update": "force_room_or_prompt_resync_and_log_parser_mismatch",
    "failed_command": "apply_cooldown_and_choose_verified_fallback_action",
    "unchanged_state_action": "abort_repeating_action_and_switch_objective",
    "unexpected_response": "inspect_raw_capture_and_avoid_blind_retry",
    "stalled_objective": "escalate_course_correction_or_explore_new_frontier",
    "recurring_objective": "cooldown_current_objective_and_select_alternative",
    "capture_timeout": "verify_prompt_format_and_bridge_heartbeat_before_retry",
}


@dataclass
class ObjectiveContext:
    objective: str
    task_type: str
    reason: str
    target: Optional[str] = None
    module: str = "dod_bot_pkg/orchestrator.py"
    method: str = "BotOrchestrator.step_once"
    metadata: dict[str, Any] = field(default_factory=dict)
    started_ts: float = 0.0


@dataclass
class RedundancyDecision:
    redundant: bool
    new_info_expected: bool
    reason: str
    category: str = ""
    alternative_action: str = ""
    semantic_key: str = ""
    repeat_count: int = 0


def _now_iso(wall_clock: Optional[Callable[[], float]] = None) -> str:
    ts = float(wall_clock()) if wall_clock is not None else time.time()
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()


def _stable_hash(payload: Any) -> str:
    raw = json.dumps(payload, sort_keys=True, default=str, ensure_ascii=False)
    return hashlib.sha256(raw.encode("utf-8", errors="replace")).hexdigest()[:16]


def _normalize_response_hash(lines: list[str]) -> str:
    cleaned = [re.sub(r"\s+", " ", strip_ansi(l).strip().lower()) for l in lines if strip_ansi(l).strip()]
    return _stable_hash(cleaned)


def _compact_state(db: BotDatabase) -> dict[str, Any]:
    st = db.get_character_state()
    return {
        "char_name": st.get("char_name"),
        "level": st.get("level"),
        "hp_cur": st.get("hp_cur"),
        "hp_max": st.get("hp_max"),
        "resource_cur": st.get("resource_cur"),
        "resource_max": st.get("resource_max"),
        "mv_cur": st.get("mv_cur"),
        "mv_max": st.get("mv_max"),
        "xp_cur": st.get("xp_cur"),
        "xp_needed": st.get("xp_needed"),
        "inventory_count": st.get("inventory_count", 0),
        "total_copper": st.get("total_copper"),
        "position": st.get("position"),
        "in_combat": bool(st.get("in_combat")),
        "room_vnum": st.get("room_vnum"),
        "room_key": st.get("room_key"),
        "room_title": st.get("room_title"),
        "room_area": st.get("room_area"),
        "light_needed": bool(db.get_kv("light_needed")),
    }


def _semantic_state_diff(pre: dict[str, Any], post: dict[str, Any]) -> dict[str, dict[str, Any]]:
    diff: dict[str, dict[str, Any]] = {}
    keys = (
        "level", "hp_cur", "resource_cur", "mv_cur", "xp_cur",
        "inventory_count", "total_copper", "position", "in_combat",
        "room_vnum", "room_key", "room_title", "room_area", "light_needed",
    )
    for k in keys:
        if pre.get(k) != post.get(k):
            diff[k] = {"before": pre.get(k), "after": post.get(k)}
    return diff


def _infer_caller_frame() -> tuple[str, str, Optional[int]]:
    """Return the nearest authoritative dod_bot_pkg (rel_module, func_name, lineno) outside gate/intel."""
    skip = {"live_intelligence.py", "command_gate.py"}
    frame = inspect.currentframe()
    try:
        cur = frame.f_back if frame else None
        while cur is not None:
            fname = cur.f_code.co_filename.replace("\\", "/")
            if "/dod_bot_pkg/" in fname:
                base = fname.rsplit("/", 1)[-1]
                if base not in skip:
                    rel = "dod_bot_pkg/" + fname.split("/dod_bot_pkg/", 1)[1]
                    qual = cur.f_code.co_name
                    self_obj = cur.f_locals.get("self")
                    if self_obj is not None:
                        qual = f"{type(self_obj).__name__}.{qual}"
                    return rel, qual, int(cur.f_lineno)
            cur = cur.f_back
    finally:
        del frame
    return "dod_bot_pkg/brain.py", "BotBrain._transport_send_and_capture", None


def _normalize_module_rel(target_module: str) -> str:
    clean = str(target_module or "").strip().replace("\\", "/")
    if clean.startswith("./"):
        clean = clean[2:]
    if not clean.startswith("dod_bot_pkg/"):
        clean = f"dod_bot_pkg/{clean}"
    return clean


class LiveIntelligenceEngine:
    """Single-pass live observation, decision tracing, anti-loop, diagnosis, and safe remediation."""

    def __init__(
        self,
        db: BotDatabase,
        *,
        session_id: Optional[str] = None,
        simulation_isolated: bool = False,
        repo_root: Optional[str | Path] = None,
        clock: Optional[Callable[[], float]] = None,
        wall_clock: Optional[Callable[[], float]] = None,
        capture_id_provider: Optional[Callable[[], Optional[str]]] = None,
        capture_seq_provider: Optional[Callable[[], int]] = None,
        active_secrets_provider: Optional[Callable[[], list[str]]] = None,
        unchanged_action_limit: int = 3,
        unchanged_action_window_sec: float = 45.0,
        stalled_objective_limit: int = 4,
    ) -> None:
        self.db = db
        self.session_id = session_id or f"sess_{uuid.uuid4().hex[:10]}"
        self.simulation_isolated = bool(simulation_isolated)
        self.default_provenance = "simulated" if self.simulation_isolated else "observed"
        self.repo_root = Path(repo_root).resolve() if repo_root else Path(__file__).resolve().parent.parent
        self._clock = clock or time.monotonic
        self._wall_clock = wall_clock
        self._capture_id_provider = capture_id_provider or (lambda: None)
        self._capture_seq_provider = capture_seq_provider or (lambda: 0)
        self._active_secrets_provider = active_secrets_provider or (lambda: [])

        self.unchanged_action_limit = max(2, int(unchanged_action_limit))
        self.unchanged_action_window_sec = max(5.0, float(unchanged_action_window_sec))
        self.stalled_objective_limit = max(2, int(stalled_objective_limit))

        self._trace_seq: int = 0
        self._objective_stack: list[ObjectiveContext] = []
        self._active_modules: dict[str, int] = {}

        # Semantic epochs bumped when incoming Telnet lines report genuine world changes
        self.mob_event_epoch: int = 0
        self.affect_epoch: int = 0
        self.inventory_event_epoch: int = 0
        self.raw_chunks_observed: int = 0
        self.raw_bytes_observed: int = 0
        self.lines_observed: int = 0
        self.last_line_monotonic: float = 0.0

        # Anti-loop memory
        # family_key -> list of (ts, semantic_fp, room_key, response_hash)
        self._query_history: dict[str, deque[tuple[float, tuple[Any, ...], str, str]]] = {}
        # cmd_norm -> list of (ts, semantic_fp, response_hash, outcome)
        self._action_history: dict[str, deque[tuple[float, tuple[Any, ...], str, str]]] = {}
        # (room_key, cmd_norm) -> (ts, fail_count, last_reason, env_fp)
        self._failed_move_history: dict[tuple[str, str], tuple[float, int, str, tuple[Any, ...]]] = {}
        # Recent objective progress entries: (obj_key, progress_sig, ts)
        self._objective_history: deque[tuple[str, tuple[Any, ...], float]] = deque(maxlen=24)

        self.last_redundancy_decision: Optional[RedundancyDecision] = None
        self.last_trace_id: Optional[str] = None
        self.last_diagnosis: Optional[dict[str, Any]] = None
        self.integration: Optional[Any] = None

    def reset_transient_state(self) -> None:
        """Reset transient per-session anti-loop history on character switch."""
        self._query_history.clear()
        self._action_history.clear()
        self._failed_move_history.clear()
        self._objective_history.clear()
        self._objective_stack.clear()
        self._active_modules.clear()
        self.last_redundancy_decision = None
        self.last_trace_id = None
        self.last_diagnosis = None

    # ------------------------------------------------------------------
    # 1. Single-pass raw stream observation (epochs & counters only; zero re-parsing)
    # ------------------------------------------------------------------
    def observe_raw_bytes_chunk(self, raw_bytes: bytes) -> None:
        if not raw_bytes:
            return
        self.raw_chunks_observed += 1
        self.raw_bytes_observed += len(raw_bytes)
        self.last_line_monotonic = float(self._clock())

    def observe_processed_line(self, plain_text: str, *, parsed_kind: Optional[str] = None) -> None:
        """Update semantic world-change epochs after BotBrain has processed a line exactly once."""
        self.lines_observed += 1
        self.last_line_monotonic = float(self._clock())
        clean = str(plain_text or "").strip()
        if not clean:
            return
        if parsed_kind in ("combat_kill", "combat_death") or _MOB_EVENT_RE.search(clean):
            self.mob_event_epoch += 1
        if parsed_kind == "spell_affect" or _AFFECT_EVENT_RE.search(clean):
            self.affect_epoch += 1

    def attach_to_telnet_client(
        self,
        client: TelnetLineClient,
        *,
        capture_recorder: Optional[Any] = None,
    ) -> None:
        """Attach a strictly single-pass raw byte observer to TelnetLineClient without altering framing."""
        prev = getattr(client, "_on_raw_bytes", None)

        def _hook(chunk: bytes) -> None:
            self.observe_raw_bytes_chunk(chunk)
            if capture_recorder is not None:
                try:
                    capture_recorder.record_raw_bytes_chunk(chunk)
                except Exception as exc:
                    logger.debug("Raw chunk capture failed: %s", exc)
            if prev is not None:
                prev(chunk)

        client._on_raw_bytes = _hook

    # ------------------------------------------------------------------
    # 2. Objective context & active execution-path tracking
    # ------------------------------------------------------------------
    @contextmanager
    def enter_objective(
        self,
        *,
        objective: str,
        task_type: str,
        reason: str = "",
        target: Optional[str] = None,
        module: Optional[str] = None,
        method: Optional[str] = None,
        metadata: Optional[dict[str, Any]] = None,
    ) -> Iterator[ObjectiveContext]:
        hint_mod, hint_sym = TASK_MODULE_HINTS.get(
            str(task_type or "").strip().lower(),
            ("dod_bot_pkg/orchestrator.py", "BotOrchestrator.step_once"),
        )
        eff_mod = _normalize_module_rel(module or hint_mod)
        eff_method = method or hint_sym
        ctx = ObjectiveContext(
            objective=str(objective or task_type or "unspecified"),
            task_type=str(task_type or "unspecified"),
            reason=str(reason or ""),
            target=str(target) if target is not None else None,
            module=eff_mod,
            method=eff_method,
            metadata=dict(metadata or {}),
            started_ts=float(self._clock()),
        )
        self._objective_stack.append(ctx)
        self._active_modules[eff_mod] = self._active_modules.get(eff_mod, 0) + 1
        orch_mod = "dod_bot_pkg/orchestrator.py"
        if eff_mod != orch_mod:
            self._active_modules[orch_mod] = self._active_modules.get(orch_mod, 0) + 1
        try:
            yield ctx
        finally:
            if self._objective_stack and self._objective_stack[-1] is ctx:
                self._objective_stack.pop()
            elif ctx in self._objective_stack:
                self._objective_stack.remove(ctx)
            for m in ({eff_mod, orch_mod}):
                cnt = self._active_modules.get(m, 0) - 1
                if cnt <= 0:
                    self._active_modules.pop(m, None)
                else:
                    self._active_modules[m] = cnt

    def current_objective(self) -> Optional[ObjectiveContext]:
        return self._objective_stack[-1] if self._objective_stack else None

    def active_modules(self) -> list[str]:
        return sorted(m for m, c in self._active_modules.items() if c > 0)

    def is_module_active(self, module_path: str) -> bool:
        norm = _normalize_module_rel(module_path)
        return self._active_modules.get(norm, 0) > 0

    def snapshot_state(self) -> dict[str, Any]:
        return _compact_state(self.db)

    def current_capture_seq(self) -> int:
        try:
            return int(self._capture_seq_provider() or 0)
        except Exception:
            return 0

    def _scrub_lines(self, lines: list[str], limit: int = 30) -> list[str]:
        secrets = self._active_secrets_provider()
        out: list[str] = []
        for raw in lines[:limit]:
            plain = strip_ansi(str(raw or ""))
            out.append(scrub_log_text(plain, extra_secrets=secrets)[:400])
        return out

    # ------------------------------------------------------------------
    # 3. Semantic Anti-Loop & Information-Gain Analysis
    # ------------------------------------------------------------------
    def _semantic_fp_for_query(self, family: str, state: dict[str, Any], cmd_norm: str) -> tuple[Any, ...]:
        if family == "where":
            return (
                str(state.get("room_area") or "").strip().lower(),
                bool(state.get("in_combat")),
                self.mob_event_epoch,
            )
        if family == "look":
            return (
                state.get("room_vnum"),
                str(state.get("room_key") or ""),
                bool(state.get("in_combat")),
                bool(state.get("light_needed")),
                self.mob_event_epoch,
            )
        if family == "score":
            return (
                state.get("level"),
                state.get("xp_cur"),
                bool(state.get("in_combat")),
                str(state.get("position") or "").lower(),
                self.affect_epoch,
            )
        if family == "affects":
            return (
                bool(state.get("in_combat")),
                self.affect_epoch,
                state.get("level"),
            )
        if family in ("inventory", "equipment"):
            return (
                int(state.get("inventory_count") or 0),
                state.get("total_copper"),
                str(state.get("room_key") or ""),
                self.inventory_event_epoch,
            )
        if family == "consider":
            return (str(state.get("room_key") or ""), cmd_norm)
        return (
            str(state.get("room_area") or "").strip().lower(),
            bool(state.get("in_combat")),
        )

    def _semantic_fp_for_action(self, state: dict[str, Any]) -> tuple[Any, ...]:
        return (
            state.get("room_vnum"),
            str(state.get("room_key") or ""),
            str(state.get("position") or "").lower(),
            bool(state.get("in_combat")),
            int(state.get("inventory_count") or 0),
            state.get("total_copper"),
            bool(state.get("light_needed")),
            state.get("xp_cur"),
            self.mob_event_epoch,
            self.inventory_event_epoch,
        )

    def _move_env_fp(self, state: dict[str, Any]) -> tuple[Any, ...]:
        return (
            str(state.get("position") or "").lower(),
            bool(state.get("light_needed")),
            int(state.get("inventory_count") or 0),
            bool(state.get("in_combat")),
            state.get("level"),
        )

    def evaluate_command_redundancy(
        self,
        command: str,
        *,
        cooldown_key: Optional[str] = None,
        respect_cooldown: bool = True,
        state: Optional[dict[str, Any]] = None,
    ) -> RedundancyDecision:
        """Determine whether issuing *command* is expected to yield new information or progress."""
        cmd_clean = str(command or "").strip()
        cmd_norm = cmd_clean.lower()
        if not cmd_norm:
            return RedundancyDecision(False, True, "empty_or_pager_advance")

        first_word = cmd_norm.split(None, 1)[0]
        if first_word in SAFETY_EXEMPT_PREFIXES:
            return RedundancyDecision(False, True, "safety_critical_exempt")

        st = state if state is not None else _compact_state(self.db)
        now = float(self._clock())
        room_key = str(st.get("room_key") or "")

        # 1. Informational / read-only query commands (including `where`)
        policy = INFO_QUERY_POLICIES.get(first_word)
        if policy is not None and respect_cooldown:
            family = str(policy["family"])
            sem_key = cmd_norm if family == "consider" else family
            sem_fp = self._semantic_fp_for_query(family, st, cmd_norm)
            ttl = float(policy["ttl_sec"])
            room_ttl = float(policy["room_change_ttl_sec"])
            max_unch = int(policy["max_unchanged"])
            hist = self._query_history.get(sem_key)
            if hist:
                recent_same = 0
                last_age: Optional[float] = None
                for ts, old_fp, old_rk, _ in reversed(hist):
                    age = now - ts
                    eff_ttl = ttl if (old_rk == room_key) else room_ttl
                    if eff_ttl <= 0.0 or age > eff_ttl:
                        break
                    if old_fp == sem_fp:
                        recent_same += 1
                        if last_age is None:
                            last_age = age
                    else:
                        break
                if recent_same >= max_unch:
                    cat = "repeated_where" if family == "where" else "repeated_command"
                    alt = ALTERNATIVE_ACTIONS[cat]
                    dec = RedundancyDecision(
                        redundant=True,
                        new_info_expected=False,
                        reason=(
                            f"No new info expected for '{cmd_clean}': sent {recent_same}x within "
                            f"{round(last_age or 0.0, 1)}s with unchanged {family} state "
                            f"(area={st.get('room_area')!r}, room={room_key!r})."
                        ),
                        category=cat,
                        alternative_action=alt,
                        semantic_key=sem_key,
                        repeat_count=recent_same,
                    )
                    self.last_redundancy_decision = dec
                    return dec
            return RedundancyDecision(False, True, f"new_info_expected:{family}", semantic_key=sem_key)

        # 2. Repeated failed directional moves with identical local environment
        if cmd_norm in DIRECTION_VERBS and respect_cooldown and room_key:
            prev_fail = self._failed_move_history.get((room_key, cmd_norm))
            if prev_fail is not None:
                f_ts, f_cnt, f_reason, f_env = prev_fail
                if f_cnt >= 2 and (now - f_ts) <= 60.0 and f_env == self._move_env_fp(st):
                    dec = RedundancyDecision(
                        redundant=True,
                        new_info_expected=False,
                        reason=(
                            f"Direction '{cmd_clean}' from '{room_key}' already failed {f_cnt}x "
                            f"({f_reason}) within {round(now - f_ts, 1)}s with unchanged position/inventory/light."
                        ),
                        category="invalid_movement",
                        alternative_action=ALTERNATIVE_ACTIONS["invalid_movement"],
                        semantic_key=f"move:{room_key}:{cmd_norm}",
                        repeat_count=f_cnt,
                    )
                    self.last_redundancy_decision = dec
                    return dec

        # 3. Repeated general non-combat actions producing identical response and unchanged semantic state
        if respect_cooldown and not st.get("in_combat") and first_word not in ("kill", "k", "cast", "c"):
            ahist = self._action_history.get(cmd_norm)
            if ahist:
                sem_act = self._semantic_fp_for_action(st)
                same_resp_count = 0
                ref_hash: Optional[str] = None
                for ts, old_fp, r_hash, _ in reversed(ahist):
                    if (now - ts) > self.unchanged_action_window_sec:
                        break
                    if old_fp == sem_act and (ref_hash is None or r_hash == ref_hash):
                        ref_hash = r_hash
                        same_resp_count += 1
                    else:
                        break
                if same_resp_count >= self.unchanged_action_limit:
                    dec = RedundancyDecision(
                        redundant=True,
                        new_info_expected=False,
                        reason=(
                            f"Action '{cmd_clean}' ran {same_resp_count}x within "
                            f"{int(self.unchanged_action_window_sec)}s with identical response and unchanged state."
                        ),
                        category="unchanged_state_action",
                        alternative_action=ALTERNATIVE_ACTIONS["unchanged_state_action"],
                        semantic_key=f"action:{cmd_norm}",
                        repeat_count=same_resp_count,
                    )
                    self.last_redundancy_decision = dec
                    return dec

        return RedundancyDecision(False, True, "state_changed_or_unseen")

    # ------------------------------------------------------------------
    # 4. Decision Trace Recording & Autonomous Root-Cause Diagnosis
    # ------------------------------------------------------------------
    def record_command_trace(
        self,
        *,
        command: str,
        cooldown_key: Optional[str],
        outcome: str,
        lines: list[str],
        pre_state: dict[str, Any],
        post_state: Optional[dict[str, Any]] = None,
        failure_reason: Optional[str] = None,
        duration_ms: float = 0.0,
        raw_seq_start: Optional[int] = None,
        raw_seq_end: Optional[int] = None,
        redundancy: Optional[RedundancyDecision] = None,
        unknown_lines_delta: int = 0,
        provenance: Optional[str] = None,
    ) -> dict[str, Any]:
        """Persist a full causal trace for a CommandGate attempt and auto-diagnose defects."""
        now_mono = float(self._clock())
        post = post_state if post_state is not None else _compact_state(self.db)
        diff = _semantic_state_diff(pre_state, post)
        state_changed = bool(diff)
        safe_lines = self._scrub_lines(lines)
        resp_hash = _normalize_response_hash(lines)
        cmd_clean = str(command or "").strip()
        cmd_norm = (cmd_clean or "<empty_enter>").lower()
        first_word = cmd_norm.split(None, 1)[0] if cmd_clean else ""
        eff_prov = provenance if provenance in LIVE_DIAG_PROVENANCES else self.default_provenance

        ctx = self.current_objective()
        call_mod, call_sym, call_line = _infer_caller_frame()
        modules_involved = list(dict.fromkeys(([ctx.module] if ctx else []) + [call_mod, "dod_bot_pkg/command_gate.py"]))
        active_method = ctx.method if (ctx and call_mod == "dod_bot_pkg/orchestrator.py") else call_sym

        self._trace_seq += 1
        trace_id = f"tr_{self.session_id[-6:]}_{self._trace_seq:05d}_{uuid.uuid4().hex[:4]}"
        ended_iso = _now_iso(self._wall_clock)
        self.db.record_decision_trace(
            trace_id=trace_id,
            session_id=self.session_id,
            capture_id=self._capture_id_provider(),
            seq=self._trace_seq,
            started_at=ended_iso,
            ended_at=ended_iso,
            duration_ms=round(max(0.0, float(duration_ms)), 2),
            originating_objective=(ctx.objective if ctx else "direct_or_reactive"),
            planner_task=(ctx.task_type if ctx else "direct"),
            planner_reason=(ctx.reason if ctx else ""),
            planner_target=(ctx.target if ctx else None),
            modules_involved=modules_involved,
            active_method=active_method,
            command=cmd_clean or "<ENTER>",
            command_norm=cmd_norm,
            cooldown_key=cooldown_key or cmd_norm,
            gate_outcome=outcome,
            failure_reason=failure_reason,
            redundant_blocked=bool(redundancy and redundancy.redundant),
            new_info_expected=(True if redundancy is None else bool(redundancy.new_info_expected)),
            new_info_reason=(redundancy.reason if redundancy else "evaluated_ok"),
            pre_state=pre_state,
            post_state=post,
            state_changed=state_changed,
            response_lines=safe_lines,
            response_hash=resp_hash,
            raw_event_seq_start=raw_seq_start,
            raw_event_seq_end=raw_seq_end,
            provenance=eff_prov,
        )
        self.last_trace_id = trace_id

        # Update semantic anti-loop memories for transmitted commands
        room_key = str(pre_state.get("room_key") or "")
        if outcome == "ok" and first_word in INVENTORY_MUTATING_VERBS:
            self.inventory_event_epoch += 1
        if outcome in ("ok", "failed", "refused_move"):
            policy = INFO_QUERY_POLICIES.get(first_word)
            if policy is not None:
                fam = str(policy["family"])
                sem_key = cmd_norm if fam == "consider" else fam
                dq = self._query_history.setdefault(sem_key, deque(maxlen=12))
                dq.append((now_mono, self._semantic_fp_for_query(fam, pre_state, cmd_norm), room_key, resp_hash))
            elif cmd_norm in DIRECTION_VERBS and room_key:
                if outcome in ("refused_move", "failed"):
                    prev = self._failed_move_history.get((room_key, cmd_norm))
                    cnt = (prev[1] + 1) if prev else 1
                    self._failed_move_history[(room_key, cmd_norm)] = (
                        now_mono, cnt, str(failure_reason or outcome), self._move_env_fp(pre_state)
                    )
                else:
                    self._failed_move_history.pop((room_key, cmd_norm), None)
            elif not pre_state.get("in_combat") and first_word:
                adq = self._action_history.setdefault(cmd_norm, deque(maxlen=12))
                adq.append((now_mono, self._semantic_fp_for_action(pre_state), resp_hash, outcome))

        # Run autonomous diagnosis rules on this trace
        diagnosis = self._diagnose_command_trace(
            trace_id=trace_id,
            ctx=ctx,
            call_mod=call_mod,
            call_sym=call_sym,
            call_line=call_line,
            command=cmd_clean,
            cmd_norm=cmd_norm,
            cooldown_key=str(cooldown_key or cmd_norm),
            outcome=outcome,
            failure_reason=failure_reason,
            safe_lines=safe_lines,
            pre_state=pre_state,
            post_state=post,
            state_diff=diff,
            redundancy=redundancy,
            unknown_lines_delta=unknown_lines_delta,
            provenance=eff_prov,
        )

        # If this was genuine live observed traffic succeeding cleanly, check pending post-restart remediations
        if diagnosis is None and eff_prov == "observed" and outcome == "ok":
            self._observe_live_success_for_remediations(
                trace_id=trace_id,
                modules_involved=modules_involved,
                command=cmd_norm,
            )

        return {"trace_id": trace_id, "state_changed": state_changed, "diagnosis": diagnosis}

    def _attribute_responsible_code(
        self,
        category: str,
        *,
        cooldown_key: str,
        call_mod: str,
        call_sym: str,
        call_line: Optional[int],
        ctx: Optional[ObjectiveContext],
    ) -> tuple[str, str, Optional[int]]:
        cd_low = cooldown_key.lower()
        if category == "repeated_where":
            if "mapper" in cd_low or call_mod.endswith("/mapper.py"):
                return "dod_bot_pkg/mapper.py", "WorldMapper._resolve_area_via_where", 885
            if "hunting" in cd_low or call_mod.endswith("/hunting.py"):
                return "dod_bot_pkg/hunting.py", "HuntingManager.query_where_targets", 1672
            return call_mod, call_sym, call_line
        if category == "invalid_movement":
            return "dod_bot_pkg/mapper.py", "WorldMapper.move_direction", call_line if call_mod.endswith("/mapper.py") else None
        if category == "inappropriate_target":
            if ctx and ctx.task_type in ("combat", "boss"):
                return "dod_bot_pkg/combat.py", "CombatEngine.run_combat_step", None
            return "dod_bot_pkg/hunting.py", "HuntingManager.plan_hunt_step", None
        if category == "unsafe_area":
            return "dod_bot_pkg/area_readiness.py", "AreaReadinessManager.evaluate_area", None
        if category == "incorrect_state_update":
            return "dod_bot_pkg/parser.py", "StreamParser.feed_line", None
        if category == "capture_timeout":
            return "dod_bot_pkg/brain.py", "BotBrain._transport_send_and_capture", None
        if category in ("stalled_objective", "recurring_objective"):
            return (ctx.module, ctx.method, None) if ctx else ("dod_bot_pkg/planner.py", "TaskPlanner.plan_next_task", None)
        return call_mod, call_sym, call_line

    def _diagnose_command_trace(
        self,
        *,
        trace_id: str,
        ctx: Optional[ObjectiveContext],
        call_mod: str,
        call_sym: str,
        call_line: Optional[int],
        command: str,
        cmd_norm: str,
        cooldown_key: str,
        outcome: str,
        failure_reason: Optional[str],
        safe_lines: list[str],
        pre_state: dict[str, Any],
        post_state: dict[str, Any],
        state_diff: dict[str, dict[str, Any]],
        redundancy: Optional[RedundancyDecision],
        unknown_lines_delta: int,
        provenance: str,
    ) -> Optional[dict[str, Any]]:
        joined = "\n".join(safe_lines)
        category: Optional[str] = None
        severity = "medium"
        summary = ""
        root_cause = ""
        recommended = ""

        if outcome == "blocked_redundant" and redundancy is not None:
            category = redundancy.category or "repeated_command"
            severity = "medium" if category == "repeated_where" else "low"
            summary = f"Suppressed redundant command '{command}' ({category})"
            root_cause = redundancy.reason
            recommended = (
                "Cache area/target query results keyed by semantic state (area/room/mob-event epoch) "
                "instead of relying on CommandGate cooldowns cleared on outcome='ok'."
                if category == "repeated_where"
                else f"Stop re-issuing '{command}' until semantic state advances; switch to {redundancy.alternative_action}."
            )
        elif outcome in ("blocked_repeat", "blocked_lockout"):
            category = "repeated_where" if cmd_norm == "where" else "repeated_command"
            severity = "critical" if outcome == "blocked_lockout" else "high"
            summary = f"CommandGate halted '{command}' ({outcome})"
            root_cause = str(failure_reason or "Repeated identical command triggered spam guard.")
            recommended = "Gate the caller on semantic state progress before re-dispatching the same verb."
        elif outcome == "refused_move":
            category = "unsafe_area" if _UNSAFE_AREA_RE.search(joined) else "invalid_movement"
            severity = "high" if category == "unsafe_area" else "medium"
            summary = f"Movement '{command}' refused from {pre_state.get('room_key') or 'unknown room'}"
            root_cause = f"MUD refused directional exit '{command}': {failure_reason or joined[:160]}"
            recommended = "Persist exit failure classification and compute an alternate BFS path excluding the refused edge."
        elif outcome == "failed":
            if _INAPPROPRIATE_TARGET_RE.search(joined) or _INAPPROPRIATE_TARGET_RE.search(str(failure_reason or "")):
                category = "inappropriate_target"
                severity = "medium"
                summary = f"Inappropriate or missing target for '{command}'"
                root_cause = f"Server rejected target/room eligibility: {failure_reason or joined[:160]}"
                recommended = "Reconcile room mob list / sanctuary flag before dispatching offensive or targeted commands."
            elif _UNSAFE_AREA_RE.search(joined):
                category = "unsafe_area"
                severity = "high"
                summary = f"Area/level restriction hit via '{command}'"
                root_cause = f"Server signaled level or zone restriction: {failure_reason or joined[:160]}"
                recommended = "Record zone level/safety lockout in AreaReadinessManager and pick a lower-tier area."
            else:
                category = "failed_command"
                severity = "low"
                summary = f"Command '{command}' failed: {failure_reason or 'rejected'}"
                root_cause = f"Caller issued '{command}' via {cooldown_key} and received refusal '{failure_reason or joined[:160]}'."
                recommended = "Check prerequisite command verification, resource/position gates, or item availability before send."
        elif outcome == "ok":
            # Detect incorrect state updates from real MUD response text
            first_word = cmd_norm.split(None, 1)[0] if cmd_norm else ""
            has_exits = any(_EXITS_RE.match(l.strip()) for l in safe_lines)
            if first_word in DIRECTION_VERBS and has_exits:
                if (
                    pre_state.get("room_key")
                    and post_state.get("room_key") == pre_state.get("room_key")
                    and post_state.get("room_vnum") == pre_state.get("room_vnum")
                    and "room_title" not in state_diff
                ):
                    category = "incorrect_state_update"
                    severity = "high"
                    summary = f"Move '{command}' returned room exits but character room state did not change"
                    root_cause = (
                        f"Directional command '{command}' returned outcome='ok' with an [Exits:] block while "
                        f"room_key remained {pre_state.get('room_key')!r} (vnum={pre_state.get('room_vnum')!r})."
                    )
                    recommended = "Inspect StreamParser room/prompt parsing and ensure room transition updates character_state."
            elif first_word == "stand" and "you stand up" in joined.lower():
                if str(post_state.get("position") or "").lower() not in ("standing", ""):
                    category = "incorrect_state_update"
                    severity = "medium"
                    summary = "Server confirmed standing but character position remained non-standing"
                    root_cause = f"Response contained 'you stand up' yet position remained {post_state.get('position')!r}."
                    recommended = "Update position transition handling in StreamParser/BotBrain.process_parsed_event."
            elif first_word in ("sleep", "rest") and f"you go to {first_word}" in joined.lower():
                expected_pos = "sleeping" if first_word == "sleep" else "resting"
                if str(post_state.get("position") or "").lower() not in (expected_pos, ""):
                    category = "incorrect_state_update"
                    severity = "medium"
                    summary = f"Server confirmed {expected_pos} but position stayed {post_state.get('position')!r}"
                    root_cause = f"Response confirmed {expected_pos} without updating character_state.position."
                    recommended = "Update position parser rule in dod_bot_pkg/parser.py."
            elif unknown_lines_delta > 0 and command:
                category = "unexpected_response"
                severity = "low"
                summary = f"Command '{command}' produced {unknown_lines_delta} unrecognized line(s)"
                root_cause = f"Parser logged {unknown_lines_delta} new unknown_lines entries for active command '{command}'."
                recommended = "Add or refine parser pattern using the persisted raw Telnet capture snippet."

        if category is None:
            return None

        resp_mod, resp_sym, resp_line = self._attribute_responsible_code(
            category,
            cooldown_key=cooldown_key,
            call_mod=call_mod,
            call_sym=call_sym,
            call_line=call_line,
            ctx=ctx,
        )
        alt_action = (redundancy.alternative_action if redundancy and redundancy.alternative_action else ALTERNATIVE_ACTIONS.get(category, "replan"))
        obj_label = f"{ctx.objective} ({ctx.task_type}: {ctx.reason})" if ctx else "direct_or_reactive"
        reconstruction = (
            f"Objective={obj_label} | Target={ctx.target if ctx else None} | "
            f"Room={pre_state.get('room_key') or 'unknown'} (vnum={pre_state.get('room_vnum')}, area={pre_state.get('room_area')}) | "
            f"Caller={call_mod}:{call_sym} | Command='{command}' (key={cooldown_key}) -> "
            f"Gate={outcome} ({failure_reason or 'ok'}) | StateDiff={list(state_diff.keys()) or ['none']} | "
            f"ResponseExcerpt='{(joined[:180] if joined else '<empty>')}'"
        )
        fp = _stable_hash(
            {
                "category": category,
                "module": resp_mod,
                "symbol": resp_sym,
                "cmd": cmd_norm.split(None, 1)[0] if cmd_norm else "",
                "room": pre_state.get("room_key") if category == "invalid_movement" else "",
                "reason": str(failure_reason or "")[:60].lower(),
            }
        )
        diag = self.db.upsert_autonomous_diagnosis(
            fingerprint=fp,
            category=category,
            severity=severity,
            provenance=provenance,
            summary=summary,
            decision_reconstruction=reconstruction,
            root_cause=root_cause,
            responsible_module=resp_mod,
            responsible_symbol=resp_sym,
            responsible_line_hint=resp_line,
            recommended_action=recommended,
            alternative_action=alt_action,
            trace_id=trace_id,
            evidence={
                "command": command,
                "cooldown_key": cooldown_key,
                "gate_outcome": outcome,
                "failure_reason": failure_reason,
                "state_diff": state_diff,
                "response_excerpt": safe_lines[:6],
                "capture_id": self._capture_id_provider(),
            },
        )
        self.last_diagnosis = diag
        return diag

    def record_capture_timeout(self, *, command: str, elapsed_sec: float, consecutive: int) -> dict[str, Any]:
        """Record an autonomous diagnosis when a transmitted command receives no prompt before timeout."""
        st = _compact_state(self.db)
        res = self.record_command_trace(
            command=command,
            cooldown_key=f"timeout:{command.strip().lower()}",
            outcome="timeout",
            lines=[],
            pre_state=st,
            post_state=st,
            failure_reason=f"capture_timeout_after_{round(elapsed_sec, 2)}s",
            duration_ms=elapsed_sec * 1000.0,
        )
        fp = _stable_hash({"category": "capture_timeout", "cmd": command.strip().lower()})
        diag = self.db.upsert_autonomous_diagnosis(
            fingerprint=fp,
            category="capture_timeout",
            severity="high" if consecutive >= 2 else "medium",
            provenance=self.default_provenance,
            summary=f"Command '{command}' timed out waiting for prompt ({round(elapsed_sec, 1)}s)",
            decision_reconstruction=(
                f"Sent '{command}' from room={st.get('room_key')!r}; no terminal prompt arrived within "
                f"{round(elapsed_sec, 2)}s (consecutive={consecutive})."
            ),
            root_cause="Either the server prompt format changed/unrecognized, output lagged past timeout, or the bridge stalled.",
            responsible_module="dod_bot_pkg/brain.py",
            responsible_symbol="BotBrain._transport_send_and_capture",
            responsible_line_hint=879,
            recommended_action="Inspect raw Telnet capture tail for unrecognized prompts or bridge disconnect events before retrying.",
            alternative_action=ALTERNATIVE_ACTIONS["capture_timeout"],
            trace_id=res["trace_id"],
            evidence={"elapsed_sec": round(elapsed_sec, 2), "consecutive": consecutive, "room_key": st.get("room_key")},
        )
        self.last_diagnosis = diag
        return diag

    def record_objective_cycle(
        self,
        *,
        task_type: str,
        reason: str,
        target: Optional[str],
        pre_state: dict[str, Any],
        post_state: dict[str, Any],
    ) -> Optional[dict[str, Any]]:
        """Detect stalled or recurring objectives that execute repeatedly without state progress."""
        now = float(self._clock())
        t_norm = str(task_type or "idle").strip().lower()
        if t_norm in ("idle", "wait", "login_recovery", "blocked", "rest", "sleep", "meditate", "recover"):
            return None
        obj_key = f"{t_norm}:{str(target or '').strip().lower()}:{str(pre_state.get('room_key') or '')}"
        prog_sig = (
            post_state.get("room_key"),
            post_state.get("room_vnum"),
            post_state.get("xp_cur"),
            post_state.get("level"),
            bool(post_state.get("in_combat")),
            int(post_state.get("inventory_count") or 0),
            post_state.get("total_copper"),
            post_state.get("hp_cur"),
            post_state.get("resource_cur"),
            post_state.get("mv_cur"),
            post_state.get("position"),
        )
        self._objective_history.append((obj_key, prog_sig, now))

        streak = 0
        for old_key, old_sig, old_ts in reversed(self._objective_history):
            if (now - old_ts) > 120.0:
                break
            if old_key == obj_key and old_sig == prog_sig:
                streak += 1
            else:
                break
        if streak < self.stalled_objective_limit:
            return None

        mod, sym = TASK_MODULE_HINTS.get(t_norm, ("dod_bot_pkg/planner.py", "TaskPlanner.plan_next_task"))
        cat = "stalled_objective" if streak >= (self.stalled_objective_limit + 1) else "recurring_objective"
        fp = _stable_hash({"category": cat, "task": t_norm, "target": str(target or "").lower(), "room": pre_state.get("room_key")})
        diag = self.db.upsert_autonomous_diagnosis(
            fingerprint=fp,
            category=cat,
            severity="high" if cat == "stalled_objective" else "medium",
            provenance=self.default_provenance,
            summary=f"Objective '{t_norm}' (target={target or 'none'}) repeated {streak}x with no progress",
            decision_reconstruction=(
                f"TaskPlanner repeatedly selected task='{t_norm}' (reason='{reason}', target={target!r}) "
                f"in room={pre_state.get('room_key')!r} for {streak} consecutive cycles without changing "
                f"room, XP, level, combat state, inventory, or copper."
            ),
            root_cause=f"Planner eligibility for '{t_norm}' remained satisfied even though previous dispatch produced no durable progress.",
            responsible_module=mod,
            responsible_symbol=sym,
            responsible_line_hint=None,
            recommended_action=f"Cooldown objective '{t_norm}' on unchanged state and route to an alternate task or frontier.",
            alternative_action=ALTERNATIVE_ACTIONS[cat],
            trace_id=self.last_trace_id,
            evidence={"task_type": t_norm, "target": target, "reason": reason, "streak": streak, "room_key": pre_state.get("room_key")},
        )
        self.last_diagnosis = diag
        return diag

    # ------------------------------------------------------------------
    # 5. Governed Safe Code Remediation & Strict Live Verification
    # ------------------------------------------------------------------
    def propose_remediation(
        self,
        *,
        diagnosis_id: str,
        target_module: str,
        target_symbol: str,
        description: str,
        patch_summary: str,
        change_kind: str = "code_patch",
        provenance: str = "inferred",
    ) -> dict[str, Any]:
        diag = self.db.get_autonomous_diagnosis(diagnosis_id)
        if diag is None:
            raise ValueError(f"Unknown diagnosis_id: {diagnosis_id}")
        rem_id = f"rem_{uuid.uuid4().hex[:10]}"
        eff_prov = provenance if provenance in LIVE_DIAG_PROVENANCES else "inferred"
        rec = self.db.create_remediation_record(
            remediation_id=rem_id,
            diagnosis_id=diagnosis_id,
            fingerprint=str(diag["fingerprint"]),
            target_module=_normalize_module_rel(target_module),
            target_symbol=str(target_symbol or ""),
            change_kind=change_kind,
            description=description,
            patch_summary=patch_summary,
            status="proposed",
            provenance=eff_prov,
        )
        self.db.update_diagnosis_status(diagnosis_id, "remediation_proposed")
        return rec

    def apply_authorized_remediation(
        self,
        remediation_id: str,
        *,
        old_text: str,
        new_text: str,
        authorized: bool,
        authorized_by: str,
        authorization_scope: str = "single_patch",
        backup_dir: Optional[str | Path] = None,
        extra_active_modules: Optional[set[str]] = None,
    ) -> dict[str, Any]:
        """Apply an exact-match authorized patch ONLY when safety checks and inactive-path checks pass."""
        rec = self.db.get_remediation_record(remediation_id)
        if rec is None:
            raise ValueError(f"Unknown remediation_id: {remediation_id}")

        target_rel = _normalize_module_rel(str(rec["target_module"]))
        active_set = set(self.active_modules()) | {_normalize_module_rel(m) for m in (extra_active_modules or set())}

        # 1. Explicit authorization check
        if not authorized or not str(authorized_by or "").strip():
            return self.db.update_remediation_record(
                remediation_id,
                status="blocked_unauthorized",
                active_paths_snapshot=sorted(active_set),
                patch_summary="Refused: explicit authorization and authorized_by are required.",
            )

        # 2. Protected safety files & path confinement
        pkg_root = (self.repo_root / "dod_bot_pkg").resolve()
        target_path = (self.repo_root / target_rel).resolve()
        if pkg_root not in target_path.parents or target_path.suffix != ".py":
            return self.db.update_remediation_record(
                remediation_id,
                status="blocked_protected_file",
                authorized_by=authorized_by,
                authorization_scope=authorization_scope,
                active_paths_snapshot=sorted(active_set),
                patch_summary=f"Refused: target '{target_rel}' escapes dod_bot_pkg/*.py boundary.",
            )
        if target_path.name in PROTECTED_SAFETY_FILES:
            return self.db.update_remediation_record(
                remediation_id,
                status="blocked_protected_file",
                authorized_by=authorized_by,
                authorization_scope=authorization_scope,
                active_paths_snapshot=sorted(active_set),
                patch_summary=f"Refused: '{target_path.name}' is a protected safety/auth/gate module.",
            )

        # 3. Never modify code while its affected execution path is active
        if target_rel in active_set:
            return self.db.update_remediation_record(
                remediation_id,
                status="blocked_active_path",
                authorized_by=authorized_by,
                authorization_scope=authorization_scope,
                active_paths_snapshot=sorted(active_set),
                patch_summary=f"Refused: execution path '{target_rel}' is currently active.",
            )

        if not target_path.exists():
            raise FileNotFoundError(f"Target module not found: {target_path}")

        original = target_path.read_text(encoding="utf-8")
        if old_text not in original or original.count(old_text) != 1:
            raise ValueError("Target old_text must match exactly once in the destination module")

        # 4. Refuse patches that remove protected safety tokens (#botstop, kill_switch_active, auth checks)
        for tok in PROTECTED_SAFETY_TOKENS:
            if old_text.count(tok) > new_text.count(tok):
                return self.db.update_remediation_record(
                    remediation_id,
                    status="blocked_protected_file",
                    authorized_by=authorized_by,
                    authorization_scope=authorization_scope,
                    active_paths_snapshot=sorted(active_set),
                    patch_summary=f"Refused: patch removes protected safety guard token '{tok}'.",
                )

        updated = original.replace(old_text, new_text, 1)
        bdir = Path(backup_dir) if backup_dir else (self.repo_root / "backups" / "remediations")
        bdir.mkdir(parents=True, exist_ok=True)
        ts_slug = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
        backup_path = bdir / f"{target_path.stem}.{remediation_id}.{ts_slug}.py.bak"
        shutil.copy2(target_path, backup_path)

        try:
            target_path.write_text(updated, encoding="utf-8")
            py_compile.compile(str(target_path), doraise=True)
        except Exception as exc:
            shutil.copy2(backup_path, target_path)
            self.db.update_remediation_record(
                remediation_id,
                status="rolled_back",
                authorized_by=authorized_by,
                authorization_scope=authorization_scope,
                active_paths_snapshot=sorted(active_set),
                backup_path=str(backup_path),
                patch_summary=f"Rolled back after compile/write error: {type(exc).__name__}: {exc}",
            )
            raise

        diff_sha = hashlib.sha256((old_text + "\n---\n" + new_text).encode("utf-8")).hexdigest()
        saved = self.db.update_remediation_record(
            remediation_id,
            status="applied_pending_restart",
            authorized_by=authorized_by,
            authorization_scope=authorization_scope,
            active_paths_snapshot=sorted(active_set),
            backup_path=str(backup_path),
            diff_sha256=diff_sha,
            restart_required=True,
        )
        self.db.update_diagnosis_status(str(rec["diagnosis_id"]), "applied_pending_restart")
        return saved

    def mark_restart_completed(self, remediation_id: str) -> dict[str, Any]:
        return self.db.update_remediation_record(
            remediation_id,
            restart_required=False,
            restart_completed_at=_now_iso(self._wall_clock),
        )

    def record_regression_verification(
        self,
        remediation_id: str,
        *,
        passed: bool,
        tests_run: int,
        evidence_source: str = "unit_test",
        summary: str = "",
    ) -> dict[str, Any]:
        """Record local regression/replay verification (NEVER promotes status to `live_verified`)."""
        rec = self.db.get_remediation_record(remediation_id)
        if rec is None:
            raise ValueError(f"Unknown remediation_id: {remediation_id}")
        if evidence_source not in LIVE_DIAG_EVIDENCE_SOURCES or evidence_source in LIVE_EVIDENCE_SOURCES:
            raise ValueError(
                f"Regression verification must use a non-live source (unit_test, offline_simulation, captured_raw_replay); got {evidence_source!r}"
            )
        prov = "simulated" if evidence_source == "offline_simulation" else "locally_verified"
        outcome = "locally_verified" if passed else "failed"
        self.db.record_diagnosis_verification(
            diagnosis_id=str(rec["diagnosis_id"]),
            remediation_id=remediation_id,
            evidence_source=evidence_source,
            provenance=prov,
            outcome=outcome,
            reason=summary or f"{tests_run} regression check(s): {'PASS' if passed else 'FAIL'}",
            evidence={"tests_run": int(tests_run), "passed": bool(passed)},
        )
        new_status = "regression_verified" if passed else "unverified"
        if rec.get("restart_required"):
            new_status = "applied_pending_restart" if passed else "unverified"
        updated = self.db.update_remediation_record(
            remediation_id,
            status=new_status,
            regression_result={"passed": bool(passed), "tests_run": int(tests_run), "source": evidence_source, "summary": summary},
        )
        self.db.update_diagnosis_status(str(rec["diagnosis_id"]), "locally_verified" if passed else "unverified")
        return updated

    def record_live_verification(
        self,
        *,
        diagnosis_id: str,
        remediation_id: Optional[str] = None,
        evidence_source: str,
        provenance: str,
        outcome: str,
        reason: str,
        trace_id: Optional[str] = None,
        capture_id: Optional[str] = None,
        evidence: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        """Record live verification status. Strictly blocks simulation/replay from being marked live_verified."""
        if outcome == "live_verified":
            if evidence_source not in LIVE_EVIDENCE_SOURCES or provenance != "observed":
                raise ValueError(
                    "Refused: `live_verified` requires real MUD evidence "
                    f"(evidence_source in {sorted(LIVE_EVIDENCE_SOURCES)}, provenance='observed'); "
                    f"got evidence_source={evidence_source!r}, provenance={provenance!r}."
                )
            if remediation_id:
                rec = self.db.get_remediation_record(remediation_id)
                if rec and rec.get("restart_required") and not rec.get("restart_completed_at"):
                    raise ValueError("Refused: remediation still requires restart before it can be marked live_verified.")

        row_id = self.db.record_diagnosis_verification(
            diagnosis_id=diagnosis_id,
            remediation_id=remediation_id,
            evidence_source=evidence_source,
            provenance=provenance,
            outcome=outcome,
            reason=reason,
            trace_id=trace_id,
            capture_id=capture_id,
            evidence=evidence or {},
        )
        if outcome in ("live_verified", "unverified", "locally_verified"):
            self.db.update_diagnosis_status(diagnosis_id, outcome)
            if remediation_id:
                rem_status = "live_verified" if outcome == "live_verified" else ("regression_verified" if outcome == "locally_verified" else "unverified")
                self.db.update_remediation_record(
                    remediation_id,
                    status=rem_status,
                    live_verification_result={
                        "outcome": outcome,
                        "evidence_source": evidence_source,
                        "provenance": provenance,
                        "reason": reason,
                        "trace_id": trace_id,
                        "capture_id": capture_id,
                    },
                )
        elif outcome in ("failed", "recurred"):
            self.db.update_diagnosis_status(diagnosis_id, "open")
        return {"verification_id": row_id, "diagnosis_id": diagnosis_id, "outcome": outcome, "provenance": provenance}

    def _observe_live_success_for_remediations(
        self,
        *,
        trace_id: str,
        modules_involved: list[str],
        command: str,
    ) -> None:
        pending = self.db.list_remediation_records(statuses=["regression_verified", "unverified"], limit=20)
        mod_set = {_normalize_module_rel(m) for m in modules_involved}
        for rec in pending:
            if rec.get("restart_required") or not rec.get("restart_completed_at"):
                continue
            if _normalize_module_rel(str(rec.get("target_module") or "")) not in mod_set:
                continue
            self.record_live_verification(
                diagnosis_id=str(rec["diagnosis_id"]),
                remediation_id=str(rec["remediation_id"]),
                evidence_source="live_production_behavior",
                provenance="observed",
                outcome="live_verified",
                reason=f"Post-restart live command '{command}' succeeded without triggering diagnosed defect.",
                trace_id=trace_id,
                capture_id=self._capture_id_provider(),
            )

    def get_summary(self) -> dict[str, Any]:
        base = self.db.get_live_intelligence_summary()
        base.update(
            {
                "session_id": self.session_id,
                "mode": "simulated_sandbox" if self.simulation_isolated else "live_runtime",
                "raw_chunks_observed": self.raw_chunks_observed,
                "raw_bytes_observed": self.raw_bytes_observed,
                "lines_observed": self.lines_observed,
                "active_modules": self.active_modules(),
                "last_trace_id": self.last_trace_id,
                "capture_id": self._capture_id_provider(),
            }
        )
        return base


async def capture_passive_telnet_banner(
    *,
    host: str = "tdod.org",
    port: int = 4000,
    db: BotDatabase,
    read_window_sec: float = 1.8,
    connect_timeout_sec: float = 5.0,
) -> dict[str, Any]:
    """Read-only diagnostic: capture live raw Telnet banner bytes from *host*:*port* with ZERO commands sent."""
    from dod_bot_pkg.replay_sim import TelnetCaptureRecorder

    recorder = TelnetCaptureRecorder(
        db,
        label=f"passive_banner_{host}_{port}",
        source="live_telnet_banner",
        provenance="captured_raw",
    )
    cap_id = recorder.start(metadata={"host": host, "port": int(port), "read_only": True, "commands_sent": 0})
    intel = LiveIntelligenceEngine(
        db,
        simulation_isolated=False,
        capture_id_provider=lambda: cap_id,
        capture_seq_provider=lambda: recorder.seq,
    )
    emitted_lines: list[tuple[str, str, bool]] = []
    client = TelnetLineClient(
        host=host,
        port=int(port),
        on_line=lambda raw, plain, hint: (
            emitted_lines.append((raw, plain, hint)),
            recorder.record_line_event(
                db=db,
                raw_ansi=raw,
                plain_text=plain,
                is_prompt_hint=hint,
                parsed_kind="login_banner",
                pre_state=None,
                pre_room=None,
            ),
            intel.observe_processed_line(plain, parsed_kind="login_banner"),
        ),
        connect_timeout_sec=connect_timeout_sec,
    )
    intel.attach_to_telnet_client(client, capture_recorder=recorder)
    try:
        await client.connect()
        await asyncio.sleep(max(0.2, float(read_window_sec)))
    finally:
        await client.close(reason="passive_banner_complete", notify_disconnect=False)
        recorder.stop(
            metadata_updates={
                "bytes_received": intel.raw_bytes_observed,
                "chunks_received": intel.raw_chunks_observed,
                "lines_emitted": len(emitted_lines),
                "commands_sent": 0,
            }
        )
    return {
        "capture_id": cap_id,
        "host": host,
        "port": int(port),
        "bytes_received": intel.raw_bytes_observed,
        "chunks_received": intel.raw_chunks_observed,
        "lines_emitted": len(emitted_lines),
        "commands_sent": 0,
        "provenance": "observed",
        "lines": emitted_lines,
    }
