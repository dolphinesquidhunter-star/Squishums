"""CommandGate — the ONLY path to send commands to Dawn of Demise.

Enforces Global Rule 1 & Part A.1:
- State fingerprint = (room_vnum, hp, resource, inventory_count, last_prompt).
- Same command may be sent at most 3 times in 30 seconds unless the fingerprint
  changed; the 4th attempt is blocked and raises FailedActionError (`failed_action`).
- Failure registry:
  "You do not have that item", "You can't", "You don't see", "Huh?",
  "Nothing happens", "You failed"
- Spam warning "You have entered the same command more than 20 consecutive times"
  triggers a CRITICAL log and a 5-minute (300s) global lockout.
- Escalating failure cooldowns: 30s -> 2m (120s) -> 10m (600s).
- Logs every command and outcome in SQLite `command_log`.
- Refused moves mark that `(room_key, direction)` exit blocked and are never
  retried blindly.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Optional

from dod_bot_pkg.db import BotDatabase, classify_exit_failure
from dod_bot_pkg.parser import strip_ansi

logger = logging.getLogger("dod_command_gate")

_UTC_EPOCH_FLOOR = 1_000_000_000.0
_FAKE_UTC_OFFSET = 1_700_000_000.0
_EXITS_LINE_RE = re.compile(r"^\[?\s*Exits:\s*(.*?)\]?\s*$", re.IGNORECASE)
_OPEN_CMD_RE = re.compile(r"^open\s+([a-z]+)$", re.IGNORECASE)
_UNLOCK_CMD_RE = re.compile(r"^unlock\s+([a-z]+)$", re.IGNORECASE)
_AMBIGUOUS_MOVE_REFUSAL_RE = re.compile(
    r"\b(?:turns you back|bars your (?:way|path)|blocks your (?:way|path)|"
    r"refuses? to let you|prevents? you from|cannot pass|can't pass|"
    r"repels? you|pushes? you back)\b",
    re.IGNORECASE,
)

TRANSIENT_MOVE_FAILURES: tuple[str, ...] = (
    "You are too exhausted",
    "You don't have enough movement",
    "You must be standing",
    "Nah... You feel too relaxed",
    "better stand up",
    "In your dreams",
)

STRUCTURAL_MOVE_FAILURE_PATTERNS: tuple[str, ...] = (
    "cannot go that way",
    "need a boat",
    "must be flying",
    "cannot swim",
    "can't swim",
    "is locked",
    "it's locked",
    "are not allowed",
    "only members",
    "not ready to go",
)

TRANSIENT_CONCENTRATION_OR_LAG_PATTERNS: tuple[str, ...] = (
    "lost your concentration",
    "something distracts you, and you lose your concentration",
    "this round of battle is too hectic to concentrate properly",
    "there wasn't enough time this round to complete the casting",
    "you get a mental block mid-way through the casting",
    "nearly trip in a lame attempt",
    "wait state",
    "wait a moment",
    "still recovering",
    "off balance",
    "too dizzy",
    "recover your balance",
)
MAX_TRANSIENT_POPS_IN_WINDOW = 8

FAILURE_REGISTRY: tuple[str, ...] = (
    "You do not have that item",
    "You are not using that item",
    "You can't",
    "You cannot wear",
    "You cannot wield",
    "You cannot hold",
    "You cannot use",
    "You must be level",
    "won't fit overtop",
    "can't carry that many items",
    "don't have enough copper",
    "You don't see",
    "You do not see",
    "Alas, you cannot go that way",
    "You cannot go that way",
    "Huh?",
    "Invalid Command...",
    "Invalid Command",
    "Config which option?",
    "Nothing happens",
    "You failed",
    # Combat-specific refusals/failures: resource, position, target, style, stun, unknown skill
    "You don't have enough mana",
    "Not enough mana",
    "You don't have enough blood",
    "Not enough blood",
    "not enough bp",
    "not enough psi",
    "You are too exhausted",
    "You don't have enough movement",
    "In your dreams",
    "You must be standing",
    "Nah... You feel too relaxed",
    "better stand up",
    "You are hurt far too bad for that",
    "You are too stunned to do that",
    "This fighting style is too demanding for that",
    "They aren't here",
    "They're not here",
    "Cast the spell on whom",
    "Nobody here by that name",
    "Nobody here",
    "Kill whom",
    "You aren't fighting anyone",
    "Do that to whom?",
    "magical force",
    "powerful force",
    "can't do that here",
    "cannot do that here",
    "not in a safe",
    "no fighting here",
    "You don't know that skill",
    "You don't know that spell",
    "You haven't learned",
)

SPAM_WARNING_TEXT = "You have entered the same command more than 20 consecutive times"
LOCKOUT_SECONDS = 300.0
REPEAT_WINDOW_SECONDS = 30.0
MAX_SAME_FINGERPRINT_IN_WINDOW = 3
COOLDOWN_TIERS_SECONDS: tuple[float, ...] = (30.0, 120.0, 600.0)

DIRECTION_COMMANDS = {
    "n", "north", "s", "south", "e", "east", "w", "west",
    "u", "up", "d", "down", "ne", "northeast", "nw", "northwest",
    "se", "southeast", "sw", "southwest",
}

CANON_DIR = {
    "n": "north", "north": "north",
    "s": "south", "south": "south",
    "e": "east", "east": "east",
    "w": "west", "west": "west",
    "u": "up", "up": "up",
    "d": "down", "down": "down",
    "ne": "northeast", "northeast": "northeast",
    "nw": "northwest", "northwest": "northwest",
    "se": "southeast", "southeast": "southeast",
    "sw": "southwest", "southwest": "southwest",
}


class FailedActionError(RuntimeError):
    """Raised when CommandGate blocks or fails an action (`failed_action`)."""

    code = "failed_action"


failed_action = FailedActionError


class SpamLockoutError(FailedActionError):
    """Raised when the 5-minute anti-spam lockout is active."""

    code = "spam_lockout"


@dataclass
class GateResult:
    command: str
    outcome: str  # 'ok' | 'failed' | 'refused_move'
    lines: list[str]
    failure_reason: Optional[str] = None
    cooldown_seconds: float = 0.0
    concentration_lost: bool = False
    lag_detected: bool = False
    transient_reason: Optional[str] = None


TransportSendFn = Callable[[str], Awaitable[list[str]]]
ClockFn = Callable[[], float]
IsStoppedFn = Callable[[], bool]


class CommandGate:
    """Single authorized gateway for every command sent to the MUD."""

    def __init__(
        self,
        db: BotDatabase,
        transport_send: TransportSendFn,
        is_stopped: Optional[IsStoppedFn] = None,
        clock: Optional[ClockFn] = None,
        wall_clock: Optional[ClockFn] = None,
    ) -> None:
        self.db = db
        self._transport_send = transport_send
        self._is_stopped = is_stopped or (lambda: False)
        self._clock = clock or time.monotonic
        self._wall_clock = wall_clock

        # command_norm -> list of (timestamp, fingerprint)
        self._recent_sends: dict[str, list[tuple[float, tuple[Any, ...]]]] = {}
        # command_norm -> timestamps of transient pops (concentration/lag) in 30s window
        self._transient_pops: dict[str, list[float]] = {}
        # cooldown_key -> (fail_count, cooldown_until_ts)
        self._cooldowns: dict[str, tuple[int, float]] = {}
        # A command whose transport returned no capture or raised after dispatch is uncertain.
        # Block that exact command at the same state fingerprint until state changes.
        self._unconfirmed_fingerprints: dict[tuple[str, str], tuple[Any, ...]] = {}
        # Global 5-minute lockout on >20 consecutive command warning
        self._lockout_until: float = 0.0
        # Total actual wire transmissions attempted via _transport_send
        self.transmit_count: int = 0
        # Optional LiveIntelligenceEngine for semantic anti-loop & decision tracing
        self.live_intel: Optional[Any] = None
        self.integration: Optional[Any] = None
        self._sync_lockout_from_db()

    def set_live_intelligence(self, live_intel: Optional[Any]) -> None:
        self.live_intel = live_intel

    def _sync_lockout_from_db(self) -> None:
        """Reconcile in-memory spam lockout with persisted UTC expiry in DB."""
        now_clk = float(self._clock())
        now_utc = self._now_utc()
        until_utc_raw = self.db.get_kv("command_gate_lockout_until_utc")
        active_flag = bool(self.db.get_kv("command_gate_lockout_active"))
        if until_utc_raw is not None:
            try:
                until_utc = float(until_utc_raw)
            except (TypeError, ValueError):
                until_utc = 0.0
            remaining = until_utc - now_utc
            if remaining > 0.0:
                self._lockout_until = max(self._lockout_until, now_clk + remaining)
                if not active_flag:
                    self.db.set_kv("command_gate_lockout_active", True)
            else:
                if now_clk >= self._lockout_until:
                    self._lockout_until = 0.0
                if active_flag or until_utc_raw is not None:
                    self.db.set_kv("command_gate_lockout_active", False)
                    self.db.set_kv("command_gate_lockout_until_utc", None)
        elif active_flag and now_clk >= self._lockout_until:
            # Legacy flag with no expiry timestamp: enforce fail-closed bounded lockout window once
            bounded_until_utc = now_utc + LOCKOUT_SECONDS
            self.db.set_kv("command_gate_lockout_until_utc", bounded_until_utc)
            self._lockout_until = now_clk + LOCKOUT_SECONDS

    def reset_transient_state(self) -> None:
        """Reset transient per-profile state while preserving active global spam lockouts."""
        self._recent_sends.clear()
        self._transient_pops.clear()
        self._cooldowns.clear()
        if not self.is_locked_out():
            self._lockout_until = 0.0

    def _emit_live_trace(
        self,
        *,
        display_cmd: str,
        cd_key: str,
        outcome: str,
        lines: list[str],
        pre_state: Optional[dict[str, Any]],
        started_ts: float,
        failure_reason: Optional[str] = None,
        raw_seq_start: Optional[int] = None,
        redundancy: Optional[Any] = None,
        unknown_before: Optional[int] = None,
    ) -> None:
        intel = self.live_intel
        if intel is None or pre_state is None:
            return
        try:
            unk_delta = 0
            if unknown_before is not None and hasattr(self.db, "get_unknown_lines_distinct_count"):
                unk_after = int(self.db.get_unknown_lines_distinct_count(unresolved_only=True))
                unk_delta = max(0, unk_after - unknown_before)
            dur_ms = max(0.0, (self._clock() - started_ts) * 1000.0)
            raw_seq_end = intel.current_capture_seq() if hasattr(intel, "current_capture_seq") else None
            intel.record_command_trace(
                command=display_cmd,
                cooldown_key=cd_key,
                outcome=outcome,
                lines=lines,
                pre_state=pre_state,
                failure_reason=failure_reason,
                duration_ms=dur_ms,
                raw_seq_start=raw_seq_start,
                raw_seq_end=raw_seq_end,
                redundancy=redundancy,
                unknown_lines_delta=unk_delta,
            )
        except Exception as exc:
            logger.debug("live_intel trace recording skipped: %s", exc)

    def _now_utc(self) -> float:
        if self._wall_clock is not None:
            return float(self._wall_clock())
        if self._clock is not time.monotonic:
            raw = float(self._clock())
            return raw if raw >= _UTC_EPOCH_FLOOR else (_FAKE_UTC_OFFSET + raw)
        return time.time()

    def current_fingerprint(self) -> tuple[Any, ...]:
        """State fingerprint = (room vnum, room key, hp, resource, inventory count, last prompt)."""
        st = self.db.get_character_state()
        return (
            st.get("room_vnum"),
            st.get("room_key"),
            st.get("hp_cur"),
            st.get("resource_cur"),
            st.get("inventory_count", 0),
            st.get("last_prompt", ""),
        )

    def inspect_incoming_line(self, plain_line: str) -> None:
        """Watch asynchronous MUD lines for spam lockout warnings."""
        if SPAM_WARNING_TEXT.lower() in strip_ansi(plain_line).lower():
            now = self._clock()
            now_utc = self._now_utc()
            self._lockout_until = now + LOCKOUT_SECONDS
            self.db.set_kv("command_gate_lockout_active", True)
            self.db.set_kv("command_gate_lockout_until_utc", now_utc + LOCKOUT_SECONDS)
            logger.critical(
                "SPAM WARNING RECEIVED (%s) — engaging 5-minute CommandGate lockout.",
                SPAM_WARNING_TEXT,
            )

    def is_stopped(self) -> bool:
        return bool(self._is_stopped())

    def is_locked_out(self) -> bool:
        self._sync_lockout_from_db()
        return self._clock() < self._lockout_until

    def is_on_cooldown(self, key: str) -> bool:
        entry = self._cooldowns.get(key)
        if not entry:
            return False
        return self._clock() < entry[1]

    def get_cooldown_remaining(self, key: str) -> float:
        entry = self._cooldowns.get(key)
        if not entry:
            return 0.0
        return max(0.0, entry[1] - self._clock())

    def clear_cooldown(self, key: str) -> None:
        self._cooldowns.pop(key, None)

    def _apply_failure_cooldown(self, key: str, now: float) -> float:
        prev_fails, _ = self._cooldowns.get(key, (0, 0.0))
        new_fails = prev_fails + 1
        tier_idx = min(new_fails - 1, len(COOLDOWN_TIERS_SECONDS) - 1)
        cd_sec = COOLDOWN_TIERS_SECONDS[tier_idx]
        self._cooldowns[key] = (new_fails, now + cd_sec)
        return cd_sec

    def record_failure(
        self,
        command: str,
        reason: str,
        *,
        cooldown_key: Optional[str] = None,
    ) -> float:
        """Record an external/semantic refusal (e.g. taedium in combat) as a CommandGate failure."""
        key = (cooldown_key or command.strip()).lower()
        now = self._clock()
        cd_sec = self._apply_failure_cooldown(key, now)
        fp = self.current_fingerprint()
        self.db.log_command_outcome(
            command,
            fp,
            "failed",
            response_excerpt=str(reason)[:500],
            cooldown_seconds=cd_sec,
            error_detail=str(reason)[:200],
        )
        return cd_sec

    def failure_count_for(self, key_or_command: str) -> int:
        key = key_or_command.strip().lower()
        entry = self._cooldowns.get(key)
        return int(entry[0]) if entry else 0

    @staticmethod
    def match_failure_phrase(lines: list[str]) -> Optional[str]:
        for raw in lines:
            clean = strip_ansi(raw).strip()
            low = clean.lower()
            if low == "what?":
                return "What?"
            for phrase in FAILURE_REGISTRY:
                if phrase.lower() in low:
                    return phrase
        return None

    def _evaluate_exit_gate(
        self, cmd_norm: str, *, respect_cooldown: bool = True
    ) -> tuple[Optional[str], bool]:
        if cmd_norm not in DIRECTION_COMMANDS:
            return None, False
        direction = CANON_DIR[cmd_norm]
        st = self.db.get_character_state()
        room_key = st.get("room_key")
        if not room_key:
            return None, False
        ex = self.db.get_room_exit(room_key, direction)
        if not ex:
            return None, False

        cat = str(ex.get("failure_category") or "").strip().lower()
        has_block = bool(
            ex.get("is_permanent")
            or ex.get("blocked_reason")
            or ex.get("is_locked")
            or cat
        )
        if not has_block:
            return None, False

        # Legacy & Phase 2B contract: temporary failures with blocked_reason=None remain
        # immediately retryable when caller explicitly sets respect_cooldown=False.
        if cat == "temporary_failure" and not ex.get("blocked_reason"):
            if not respect_cooldown:
                return None, False
            rep = self.db.evaluate_exit_reprobe(ex, now_utc=self._now_utc())
            if not rep["should_reprobe"]:
                return str(rep["reason"]), False
            trig = str(rep.get("trigger") or "")
            return None, (trig.startswith("state_change:") or trig == "cooldown_expired")

        rep = self.db.evaluate_exit_reprobe(ex, now_utc=self._now_utc())
        if not rep["should_reprobe"]:
            return str(ex.get("blocked_reason") or rep["reason"]), False
        trig = str(rep.get("trigger") or "")
        return None, (trig.startswith("state_change:") or trig == "cooldown_expired")

    def _check_blocked_exit(self, cmd_norm: str) -> Optional[str]:
        reason, _ = self._evaluate_exit_gate(cmd_norm, respect_cooldown=True)
        return reason

    def _unconfirmed_store_key(self) -> str:
        state = self.db.get_character_state()
        char_name = str(state.get("char_name") or "").strip().lower() or "__unassigned__"
        # Unknown transport outcomes belong to the character, not the current class:
        # remort/class changes must not make an uncertain purchase or cast retryable.
        return f"command_gate_unconfirmed:{char_name}"

    def _unconfirmed_store_keys(self) -> list[str]:
        current = self._unconfirmed_store_key()
        unassigned = "command_gate_unconfirmed:__unassigned__"
        # A command may have been dispatched before login/score parsing resolved
        # the character name. Keep that pending action visible after identity loads.
        return [current] if current == unassigned else [current, unassigned]

    @staticmethod
    def _normalize_unconfirmed_command(command: str) -> str:
        text = str(command or "").strip().lower().replace("’", "'").replace("‘", "'")
        text = text.replace("'", "").replace('"', "")
        return re.sub(r"\\s+", " ", text).strip()

    def _record_unconfirmed_transport(
        self,
        display_cmd: str,
        cmd_norm: str,
        cd_key: str,
        fp: tuple[Any, ...],
        started_ts: float,
        raw_seq_start: Optional[int],
        unknown_before: Optional[int],
        pre_state: Optional[dict[str, Any]],
        reason: str,
    ) -> None:
        cd_sec = self._apply_failure_cooldown(cd_key, self._clock())
        store_key = self._unconfirmed_store_key()
        self._unconfirmed_fingerprints[(store_key, cmd_norm)] = fp
        pending = self.db.get_kv(store_key, {})
        pending_map = dict(pending) if isinstance(pending, dict) else {}
        pending_map[cmd_norm] = list(fp)
        self.db.set_kv(store_key, pending_map)
        self.db.log_command_outcome(
            display_cmd,
            fp,
            "unconfirmed",
            cooldown_seconds=cd_sec,
            error_detail=reason,
        )
        self._emit_live_trace(
            display_cmd=display_cmd,
            cd_key=cd_key,
            outcome="unconfirmed",
            lines=[],
            pre_state=pre_state,
            started_ts=started_ts,
            failure_reason=reason,
            raw_seq_start=raw_seq_start,
            unknown_before=unknown_before,
        )

    def resolve_unconfirmed_command_as_not_executed(
        self,
        command: str,
        *,
        evidence: str,
    ) -> bool:
        """Clear a pending command only after authoritative evidence proves it did not execute.

        A generic prompt/fingerprint change is not sufficient: unrelated HP ticks or
        room changes must never authorize retrying an action with an unknown outcome.
        """
        cmd_norm = self._normalize_unconfirmed_command(command)
        proof = str(evidence or "").strip()
        if not cmd_norm:
            raise ValueError("An exact command is required to reconcile an unconfirmed action.")
        if not proof:
            raise ValueError("Authoritative non-execution evidence is required before retry.")
        resolved = False
        for store_key in self._unconfirmed_store_keys():
            pending = self.db.get_kv(store_key, {})
            pending_map = dict(pending) if isinstance(pending, dict) else {}
            matching_keys = [
                key for key in pending_map
                if self._normalize_unconfirmed_command(str(key)) == cmd_norm
            ]
            memory_keys = [
                key for key_store, key in self._unconfirmed_fingerprints
                if key_store == store_key and self._normalize_unconfirmed_command(key) == cmd_norm
            ]
            if not matching_keys and not memory_keys:
                continue
            for key in set(matching_keys + memory_keys):
                pending_map.pop(key, None)
                self._unconfirmed_fingerprints.pop((store_key, key), None)
            self.db.set_kv(store_key, pending_map)
            resolved = True
        if not resolved:
            return False
        self.db.log_command_outcome(
            str(command or "").strip(),
            self.current_fingerprint(),
            "reconciled_not_executed",
            error_detail=proof[:500],
        )
        return True

    async def send(
        self,
        command: str,
        *,
        cooldown_key: Optional[str] = None,
        respect_cooldown: bool = True,
        allow_empty: bool = False,
        log_as: Optional[str] = None,
        allow_repeat_during_chargen: bool = False,
    ) -> GateResult:
        cmd_clean = "" if (command == "" and allow_empty) else command.strip()
        display_cmd = log_as if log_as is not None else (cmd_clean if cmd_clean != "" else "<ENTER>")
        cmd_norm = (log_as or cmd_clean or "<empty_enter>").lower()
        cd_key = (cooldown_key or cmd_norm).lower()
        unconfirmed_key = self._normalize_unconfirmed_command(cmd_norm)
        now = self._clock()
        fp = self.current_fingerprint()
        intel = self.live_intel
        pre_state = intel.snapshot_state() if intel is not None else None
        raw_seq_start = intel.current_capture_seq() if intel is not None else None
        unknown_before = (
            int(self.db.get_unknown_lines_distinct_count(unresolved_only=True))
            if (intel is not None and hasattr(self.db, "get_unknown_lines_distinct_count"))
            else None
        )

        if self._is_stopped():
            self.db.log_command_outcome(
                display_cmd, fp, "blocked_killswitch", error_detail="Kill switch active"
            )
            self._emit_live_trace(
                display_cmd=display_cmd, cd_key=cd_key, outcome="blocked_killswitch",
                lines=[], pre_state=pre_state, started_ts=now, failure_reason="Kill switch active",
                raw_seq_start=raw_seq_start,
            )
            raise FailedActionError("failed_action: kill switch active")

        store_key = self._unconfirmed_store_key()
        pending_source_key: Optional[str] = None
        pending_raw: Any = None
        for candidate_key in self._unconfirmed_store_keys():
            pending_store = self.db.get_kv(candidate_key, {})
            candidate_map = dict(pending_store) if isinstance(pending_store, dict) else {}
            matched_key = next(
                (
                    key for key in candidate_map
                    if self._normalize_unconfirmed_command(str(key)) == unconfirmed_key
                ),
                None,
            )
            if matched_key is not None:
                pending_source_key = candidate_key
                pending_raw = candidate_map.get(matched_key)
                memory_key = (candidate_key, matched_key)
                break
        if pending_source_key is None:
            memory_key = (store_key, unconfirmed_key)
        pending_unconfirmed_fp = self._unconfirmed_fingerprints.get(memory_key)
        if pending_unconfirmed_fp is None and isinstance(pending_raw, (list, tuple)):
            pending_unconfirmed_fp = tuple(pending_raw)
        if pending_unconfirmed_fp is not None or pending_source_key is not None:
            msg = (
                "Previous transport outcome remains unconfirmed; obtain authoritative evidence "
                "that the command did not execute before retrying"
            )
            self.db.log_command_outcome(
                display_cmd, fp, "blocked_unconfirmed_repeat", error_detail=msg
            )
            self._emit_live_trace(
                display_cmd=display_cmd, cd_key=cd_key, outcome="blocked_unconfirmed_repeat",
                lines=[], pre_state=pre_state, started_ts=now, failure_reason=msg,
                raw_seq_start=raw_seq_start,
            )
            raise FailedActionError(f"failed_action: {msg}")

        if self.is_locked_out():
            rem = round(self._lockout_until - now, 1)
            msg = f"Spam lockout ({rem}s remaining)"
            self.db.log_command_outcome(
                display_cmd, fp, "blocked_lockout", error_detail=msg
            )
            self._emit_live_trace(
                display_cmd=display_cmd, cd_key=cd_key, outcome="blocked_lockout",
                lines=[], pre_state=pre_state, started_ts=now, failure_reason=msg,
                raw_seq_start=raw_seq_start,
            )
            raise SpamLockoutError(f"failed_action: 5-minute spam lockout active ({rem}s left)")

        blocked_reason, reprobe_unlocked = self._evaluate_exit_gate(
            cmd_norm, respect_cooldown=respect_cooldown
        )
        if blocked_reason is not None:
            self.db.log_command_outcome(
                display_cmd, fp, "refused_move", error_detail=f"Exit blocked: {blocked_reason}"
            )
            self._emit_live_trace(
                display_cmd=display_cmd, cd_key=cd_key, outcome="refused_move",
                lines=[], pre_state=pre_state, started_ts=now, failure_reason=f"Exit blocked: {blocked_reason}",
                raw_seq_start=raw_seq_start,
            )
            raise FailedActionError(f"failed_action: refused move on blocked exit ({blocked_reason})")

        if respect_cooldown and not reprobe_unlocked and self.is_on_cooldown(cd_key):
            rem = round(self.get_cooldown_remaining(cd_key), 1)
            msg = f"Cooldown active ({rem}s left)"
            self.db.log_command_outcome(
                display_cmd, fp, "blocked_cooldown", error_detail=msg
            )
            self._emit_live_trace(
                display_cmd=display_cmd, cd_key=cd_key, outcome="blocked_cooldown",
                lines=[], pre_state=pre_state, started_ts=now, failure_reason=msg,
                raw_seq_start=raw_seq_start,
            )
            raise FailedActionError(f"failed_action: cooldown active for '{cd_key}' ({rem}s left)")

        # Prune >30s history and enforce max 3 identical sends per 30s without fingerprint change
        history = [
            (ts, old_fp)
            for ts, old_fp in self._recent_sends.get(cmd_norm, [])
            if (now - ts) <= REPEAT_WINDOW_SECONDS
        ]
        # Only count consecutive recent sends that share the current fingerprint;
        # if fingerprint changed since a prior send, earlier repeats are cleared.
        same_fp_count = 0
        for _, old_fp in reversed(history):
            if old_fp == fp:
                same_fp_count += 1
            else:
                break

        chargen_repeat_allowed = bool(allow_repeat_during_chargen and cd_key.startswith("creation:"))
        if (not chargen_repeat_allowed) and same_fp_count >= MAX_SAME_FINGERPRINT_IN_WINDOW:
            cd_sec = self._apply_failure_cooldown(cd_key, now)
            msg = "Blocked 4th identical command in 30s without state change"
            self.db.log_command_outcome(
                display_cmd,
                fp,
                "blocked_repeat",
                cooldown_seconds=cd_sec,
                error_detail=msg,
            )
            self._emit_live_trace(
                display_cmd=display_cmd, cd_key=cd_key, outcome="blocked_repeat",
                lines=[], pre_state=pre_state, started_ts=now, failure_reason=msg,
                raw_seq_start=raw_seq_start,
            )
            raise FailedActionError(
                f"failed_action: '{display_cmd}' sent 3 times in 30s without state change"
            )

        redundancy_dec = None
        if intel is not None and not reprobe_unlocked and log_as is None:
            redundancy_dec = intel.evaluate_command_redundancy(
                cmd_clean,
                cooldown_key=cd_key,
                respect_cooldown=respect_cooldown,
                state=pre_state,
            )
            if redundancy_dec.redundant:
                self.db.log_command_outcome(
                    display_cmd,
                    fp,
                    "blocked_redundant",
                    error_detail=redundancy_dec.reason[:200],
                )
                self._emit_live_trace(
                    display_cmd=display_cmd,
                    cd_key=cd_key,
                    outcome="blocked_redundant",
                    lines=[],
                    pre_state=pre_state,
                    started_ts=now,
                    failure_reason=redundancy_dec.reason,
                    raw_seq_start=raw_seq_start,
                    redundancy=redundancy_dec,
                )
                raise FailedActionError(
                    f"failed_action: redundant '{display_cmd}' suppressed ({redundancy_dec.reason}) "
                    f"[alternative={redundancy_dec.alternative_action}]"
                )

        history.append((now, fp))
        self._recent_sends[cmd_norm] = history

        # Dispatch through single authorized transport. An empty capture or exception
        # is not success: the command may have reached the server without a reply.
        self.transmit_count += 1
        try:
            lines = await self._transport_send(cmd_clean)
        except asyncio.CancelledError:
            self._record_unconfirmed_transport(
                display_cmd, unconfirmed_key, cd_key, fp, now, raw_seq_start, unknown_before, pre_state,
                "transport_cancelled_after_dispatch",
            )
            raise
        except Exception:
            self._record_unconfirmed_transport(
                display_cmd, unconfirmed_key, cd_key, fp, now, raw_seq_start, unknown_before, pre_state,
                "transport_exception_outcome_unknown",
            )
            raise FailedActionError(
                "failed_action: transport outcome unconfirmed; reconcile live state before retry"
            )
        if not lines or not any(strip_ansi(str(line)).strip() for line in lines):
            self._record_unconfirmed_transport(
                display_cmd, unconfirmed_key, cd_key, fp, now, raw_seq_start, unknown_before, pre_state,
                "empty_response_outcome_unknown",
            )
            raise FailedActionError(
                "failed_action: no response captured; command may have executed, reconcile before retry"
            )
        joined = "\n".join(strip_ansi(l) for l in lines)
        excerpt = joined[:500]
        is_dir_cmd = cmd_norm in DIRECTION_COMMANDS
        has_exits_line = any(_EXITS_LINE_RE.match(strip_ansi(l).strip()) for l in lines)

        for line in lines:
            self.inspect_incoming_line(line)

        if self.is_locked_out():
            self.db.log_command_outcome(
                display_cmd,
                fp,
                "blocked_lockout",
                response_excerpt=excerpt,
                cooldown_seconds=LOCKOUT_SECONDS,
                error_detail=SPAM_WARNING_TEXT,
            )
            raise SpamLockoutError(f"failed_action: {SPAM_WARNING_TEXT}")

        # Check failure registry
        failure_phrase = self.match_failure_phrase(lines)
        if failure_phrase is not None:
            cd_sec = self._apply_failure_cooldown(cd_key, self._clock())
            is_transient_move = failure_phrase.lower() in {
                p.lower() for p in TRANSIENT_MOVE_FAILURES
            }
            if is_dir_cmd:
                st = self.db.get_character_state()
                room_key = st.get("room_key")
                if is_transient_move:
                    if room_key:
                        self.db.record_exit_failure(
                            room_key,
                            CANON_DIR[cmd_norm],
                            lines,
                            fallback_outcome="temporary_failure",
                            now_utc=self._now_utc(),
                            keep_blocked_reason_null=True,
                        )
                    self.db.log_command_outcome(
                        display_cmd,
                        fp,
                        "failed",
                        response_excerpt=excerpt,
                        cooldown_seconds=cd_sec,
                        error_detail=failure_phrase,
                    )
                    self._emit_live_trace(
                        display_cmd=display_cmd, cd_key=cd_key, outcome="failed",
                        lines=lines, pre_state=pre_state, started_ts=now, failure_reason=failure_phrase,
                        raw_seq_start=raw_seq_start, redundancy=redundancy_dec, unknown_before=unknown_before,
                    )
                    return GateResult(
                        command=display_cmd,
                        outcome="failed",
                        lines=lines,
                        failure_reason=failure_phrase,
                        cooldown_seconds=cd_sec,
                    )

                cls_info = classify_exit_failure(lines, fallback_outcome="unknown_failure")
                if room_key:
                    self.db.record_exit_failure(
                        room_key,
                        CANON_DIR[cmd_norm],
                        lines,
                        fallback_outcome="unknown_failure",
                        now_utc=self._now_utc(),
                    )
                self.db.log_command_outcome(
                    display_cmd,
                    fp,
                    "refused_move",
                    response_excerpt=excerpt,
                    cooldown_seconds=cd_sec,
                    error_detail=str(cls_info["reason"]),
                )
                self._emit_live_trace(
                    display_cmd=display_cmd, cd_key=cd_key, outcome="refused_move",
                    lines=lines, pre_state=pre_state, started_ts=now, failure_reason=failure_phrase,
                    raw_seq_start=raw_seq_start, redundancy=redundancy_dec, unknown_before=unknown_before,
                )
                return GateResult(
                    command=display_cmd,
                    outcome="refused_move",
                    lines=lines,
                    failure_reason=failure_phrase,
                    cooldown_seconds=cd_sec,
                )

            self.db.log_command_outcome(
                display_cmd,
                fp,
                "failed",
                response_excerpt=excerpt,
                cooldown_seconds=cd_sec,
                error_detail=failure_phrase,
            )
            self._emit_live_trace(
                display_cmd=display_cmd, cd_key=cd_key, outcome="failed",
                lines=lines, pre_state=pre_state, started_ts=now, failure_reason=failure_phrase,
                raw_seq_start=raw_seq_start, redundancy=redundancy_dec, unknown_before=unknown_before,
            )
            return GateResult(
                command=display_cmd,
                outcome="failed",
                lines=lines,
                failure_reason=failure_phrase,
                cooldown_seconds=cd_sec,
            )

        # Catch structured directional move refusals (permanent, closed/locked door, missing key/item,
        # conditional restrictions, temporary, and explicit unknown movement refusals) when no room Exits
        # block was returned.
        if is_dir_cmd:
            joined_low = joined.lower()
            matched_struct = next(
                (pat for pat in STRUCTURAL_MOVE_FAILURE_PATTERNS if pat in joined_low),
                None,
            )
            cls_info: Optional[dict[str, Any]] = None
            if matched_struct is not None and (not has_exits_line or matched_struct == "cannot go that way"):
                cls_info = classify_exit_failure(lines, fallback_outcome=matched_struct.replace(" ", "_"))
            elif not has_exits_line and joined.strip():
                candidate = classify_exit_failure(lines, fallback_outcome="ok")
                if candidate["category"] != "unknown_failure" or _AMBIGUOUS_MOVE_REFUSAL_RE.search(joined):
                    cls_info = candidate

            if cls_info is not None:
                st = self.db.get_character_state()
                room_key = st.get("room_key")
                if cls_info["category"] == "temporary_failure":
                    cd_sec = self._apply_failure_cooldown(cd_key, self._clock())
                    if room_key:
                        self.db.record_exit_failure(
                            room_key,
                            CANON_DIR[cmd_norm],
                            lines,
                            fallback_outcome="temporary_failure",
                            now_utc=self._now_utc(),
                            keep_blocked_reason_null=True,
                        )
                    self.db.log_command_outcome(
                        display_cmd,
                        fp,
                        "failed",
                        response_excerpt=excerpt,
                        cooldown_seconds=cd_sec,
                        error_detail=str(cls_info["reason"]),
                    )
                    f_reason = str(cls_info["evidence"] or cls_info["reason"])
                    self._emit_live_trace(
                        display_cmd=display_cmd, cd_key=cd_key, outcome="failed",
                        lines=lines, pre_state=pre_state, started_ts=now, failure_reason=f_reason,
                        raw_seq_start=raw_seq_start, redundancy=redundancy_dec, unknown_before=unknown_before,
                    )
                    return GateResult(
                        command=display_cmd,
                        outcome="failed",
                        lines=lines,
                        failure_reason=f_reason,
                        cooldown_seconds=cd_sec,
                    )

                reason = str(cls_info["reason"])
                if room_key:
                    self.db.record_exit_failure(
                        room_key,
                        CANON_DIR[cmd_norm],
                        lines,
                        fallback_outcome="unknown_failure",
                        now_utc=self._now_utc(),
                    )
                self.db.log_command_outcome(
                    display_cmd,
                    fp,
                    "refused_move",
                    response_excerpt=excerpt,
                    error_detail=reason,
                )
                ref_reason = (
                    "Alas, you cannot go that way."
                    if reason == "cannot_go_that_way"
                    else str(cls_info["evidence"] or reason)
                )
                self._emit_live_trace(
                    display_cmd=display_cmd, cd_key=cd_key, outcome="refused_move",
                    lines=lines, pre_state=pre_state, started_ts=now, failure_reason=ref_reason,
                    raw_seq_start=raw_seq_start, redundancy=redundancy_dec, unknown_before=unknown_before,
                )
                return GateResult(
                    command=display_cmd,
                    outcome="refused_move",
                    lines=lines,
                    failure_reason=ref_reason,
                )

        # Check transient concentration loss / combat wait-state / lag lines:
        # Must NOT trigger 3-repeat lockout or failure cooldown escalation.
        joined_low_trans = joined.lower()
        matched_transient = next(
            (pat for pat in TRANSIENT_CONCENTRATION_OR_LAG_PATTERNS if pat in joined_low_trans),
            None,
        )
        if matched_transient is not None:
            now_trans = self._clock()
            pops = [
                ts
                for ts in self._transient_pops.get(cmd_norm, [])
                if (now_trans - ts) <= REPEAT_WINDOW_SECONDS
            ]
            if len(pops) < MAX_TRANSIENT_POPS_IN_WINDOW:
                if self._recent_sends.get(cmd_norm):
                    self._recent_sends[cmd_norm].pop()
                pops.append(now_trans)
                self._transient_pops[cmd_norm] = pops
            is_conc = ("concentration" in matched_transient) or ("concentrate" in matched_transient)
            is_lag = not is_conc
            self.db.log_command_outcome(
                display_cmd,
                fp,
                "ok",
                response_excerpt=excerpt,
                error_detail=f"transient:{matched_transient}",
            )
            self._emit_live_trace(
                display_cmd=display_cmd, cd_key=cd_key, outcome="ok",
                lines=lines, pre_state=pre_state, started_ts=now, failure_reason=f"transient:{matched_transient}",
                raw_seq_start=raw_seq_start, redundancy=redundancy_dec, unknown_before=unknown_before,
            )
            return GateResult(
                command=display_cmd,
                outcome="ok",
                lines=lines,
                concentration_lost=is_conc,
                lag_detected=is_lag,
                transient_reason=matched_transient,
            )

        # Clear prior exit block/failure when directional traversal or direct `open <dir>`/`unlock <dir>` succeeds
        if is_dir_cmd:
            st_ok = self.db.get_character_state()
            rk_ok = st_ok.get("room_key")
            if rk_ok:
                ex_prev = self.db.get_room_exit(rk_ok, CANON_DIR[cmd_norm])
                if ex_prev and (
                    ex_prev.get("failure_category")
                    or ex_prev.get("blocked_reason")
                    or ex_prev.get("is_locked")
                    or ex_prev.get("is_closed")
                ):
                    self.db.clear_exit_failure(rk_ok, CANON_DIR[cmd_norm])
        else:
            m_open = _OPEN_CMD_RE.match(cmd_clean)
            if m_open and m_open.group(1).lower() in CANON_DIR:
                d_open = CANON_DIR[m_open.group(1).lower()]
                low_j = joined.lower()
                if (
                    ("you open" in low_j or "already open" in low_j)
                    and "locked" not in low_j
                    and "cannot" not in low_j
                    and "don't have" not in low_j
                ):
                    rk_ok = self.db.get_character_state().get("room_key")
                    if rk_ok:
                        self.db.clear_exit_failure(rk_ok, d_open)
            else:
                m_unlock = _UNLOCK_CMD_RE.match(cmd_clean)
                if m_unlock and m_unlock.group(1).lower() in CANON_DIR:
                    d_unl = CANON_DIR[m_unlock.group(1).lower()]
                    low_j = joined.lower()
                    if (
                        ("click" in low_j or "unlock" in low_j)
                        and "don't have" not in low_j
                        and "doesn't fit" not in low_j
                        and "no key" not in low_j
                        and "lack the key" not in low_j
                    ):
                        rk_ok = self.db.get_character_state().get("room_key")
                        if rk_ok:
                            ex_prev = self.db.get_room_exit(rk_ok, d_unl)
                            if ex_prev:
                                self.db.upsert_room_exit(
                                    from_room_key=rk_ok,
                                    direction=d_unl,
                                    is_closed=bool(ex_prev.get("is_closed")),
                                    is_locked=False,
                                    clear_failure=True,
                                )

        # Success resets cooldown tier for cd_key
        self._cooldowns.pop(cd_key, None)
        self.db.log_command_outcome(display_cmd, fp, "ok", response_excerpt=excerpt)
        self._emit_live_trace(
            display_cmd=display_cmd, cd_key=cd_key, outcome="ok",
            lines=lines, pre_state=pre_state, started_ts=now,
            raw_seq_start=raw_seq_start, redundancy=redundancy_dec, unknown_before=unknown_before,
        )
        return GateResult(command=display_cmd, outcome="ok", lines=lines)
