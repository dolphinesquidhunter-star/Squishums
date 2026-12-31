"""Active-Play Supervisor, Lesson Learning & Automatic Fix Rules (Python 3.10+ stdlib only).

Parts 2 & 3 of Active-Play Upgrade:
- LessonFixEngine:
  - Builds context keys (task_type, area, room_or_step, class, level_bracket).
  - Consults `lessons` before actions (avoids actions with fail_count >= 3 and
    success_count == 0 for 30 minutes; prefers winners; tries untested
    alternatives with 10% probability when safe and not low HP).
  - Seeds & manages `fix_rules` (missing keyword, blocked exit, missing target,
    scroll too complex, can't carry, unrecognised prompt), promotes learned
    fixes after 2 successes, demotes after 3 failures, and writes `docs/fixes_report.txt`.
- ActivePlaySupervisor:
  - Runs every orchestrator cycle without ever overriding survival, alignment,
    bp, corpse-timer, or CommandGate rules.
  - Enforces modes ACTIVE / RECOVERING / BLOCKED (waiting allowed ONLY in RECOVERING).
  - Recovery hysteresis + safe-room check + fast regen spot preference + 90s no-gain
    escalation (other regen source -> recall -> eat/drink -> potion/scroll).
  - 5-minute progress window & 3-minute stall detector.
  - L1 -> L5 course-correction ladder on stalls or `planner_no_task`.
  - `#botwhy` formatting and periodic `docs/supervisor_report.txt` every 15 minutes.
"""

from __future__ import annotations

import logging
import math
import random
import re
import time
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional

from dod_bot_pkg.command_gate import CommandGate, FailedActionError
from dod_bot_pkg.config import BotConfig, scrub_log_text
from dod_bot_pkg.db import (
    BotDatabase,
    parse_utc_iso_any as _parse_utc_iso,
    valid_utc_epoch as _valid_utc_epoch,
)
from dod_bot_pkg.mapper import find_shortest_path
from dod_bot_pkg.parser import strip_ansi

logger = logging.getLogger("dod_supervisor")

_UTC_EPOCH_FLOOR: float = 1_000_000_000.0
_FAKE_UTC_OFFSET: float = 1_700_000_000.0

SEEDED_FIX_RULES: tuple[dict[str, str], ...] = (
    {
        "rule_id": "seed_missing_item_keyword",
        "trigger_pattern": "you do not see that here",
        "fix_action": "try_next_item_keyword",
    },
    {
        "rule_id": "seed_blocked_exit",
        "trigger_pattern": "alas, you cannot go that way",
        "fix_action": "mark_exit_blocked_and_reroute",
    },
    {
        "rule_id": "seed_missing_target",
        "trigger_pattern": "they aren't here",
        "fix_action": "rescan_room_and_pick_another_target",
    },
    {
        "rule_id": "seed_scroll_too_complex",
        "trigger_pattern": "too complex",
        "fix_action": "mark_scroll_unusable",
    },
    {
        "rule_id": "seed_cannot_carry",
        "trigger_pattern": "you can't carry that",
        "fix_action": "drop_or_store_excess",
    },
    {
        "rule_id": "seed_unrecognised_prompt",
        "trigger_pattern": "prompt format not recognised",
        "fix_action": "tolerant_prompt_parse",
    },
)


def level_bracket_for(level: Optional[int]) -> str:
    lvl = max(1, int(level or 1))
    lo = ((lvl - 1) // 5) * 5 + 1
    hi = lo + 4
    return f"{lo}-{hi}"


class LessonFixEngine:
    """Persistent mistake-learning (`lessons`) and self-healing `fix_rules`."""

    def __init__(
        self,
        db: BotDatabase,
        gate: Optional[CommandGate] = None,
        *,
        config: Optional[BotConfig] = None,
        clock: Optional[Callable[[], float]] = None,
        rng: Optional[random.Random] = None,
        fixes_report_path: Optional[str] = None,
        knowledge: Optional[Any] = None,
        world_intel: Optional[Any] = None,
        wall_clock: Optional[Callable[[], float]] = None,
    ) -> None:
        self.db = db
        self.gate = gate
        self.config = config or BotConfig()
        self._monotonic_clock = clock
        self._clock = clock or time.monotonic
        self._wall_clock = wall_clock
        self._rng = rng or random.Random()
        self.fixes_report_path = fixes_report_path or self.config.fixes_report_path
        self.knowledge = knowledge
        self.world_intel = world_intel

        self.avoid_fail_threshold = int(self.config.lesson_avoid_fail_threshold)
        self.avoid_duration_sec = float(self.config.lesson_avoid_duration_sec)
        self.explore_alt_prob = float(self.config.lesson_explore_alt_prob)
        self.promote_successes = int(self.config.fix_promote_successes)
        self.demote_failures = int(self.config.fix_demote_failures)

        self.last_lesson: str = "none"
        self.last_fix: str = "none"
        self._last_logged_fix_sig: Optional[str] = None
        self._fix_history: list[dict[str, Any]] = []
        self._unresolved: list[dict[str, Any]] = []

        self.seed_default_fix_rules()

    def seed_default_fix_rules(self) -> None:
        for rule in SEEDED_FIX_RULES:
            self.db.upsert_fix_rule(
                rule_id=rule["rule_id"],
                trigger_pattern=rule["trigger_pattern"],
                fix_action=rule["fix_action"],
                source="seeded",
                confidence=0.85,
                active=True,
            )

    @staticmethod
    def build_context_key(
        *,
        task_type: str,
        player_state: Optional[dict[str, Any]] = None,
        room_or_step: str = "",
        area: Optional[str] = None,
        class_name: Optional[str] = None,
        level: Optional[int] = None,
    ) -> str:
        st = player_state or {}
        eff_area = str(area or st.get("room_area") or "unknown").strip().lower()
        eff_room = str(room_or_step or st.get("room_key") or "none").strip().lower()
        eff_cls = str(class_name or st.get("class_name") or "unknown").strip().lower()
        eff_lvl = level if level is not None else st.get("level")
        bracket = level_bracket_for(eff_lvl)
        return f"{task_type.strip().lower()}|{eff_area}|{eff_room}|{eff_cls}|{bracket}"

    def _now_utc(self) -> float:
        if self._wall_clock is not None:
            return float(self._wall_clock())
        if self._monotonic_clock is None or self._monotonic_clock is time.monotonic:
            return float(time.time())
        val = float(self._clock())
        if val >= _UTC_EPOCH_FLOOR:
            return val
        return _FAKE_UTC_OFFSET + val

    def should_avoid(self, context_key: str, action: str) -> tuple[bool, str]:
        row = self.db.get_lesson(context_key, action)
        if not row:
            return False, ""
        fails = int(row.get("fail_count") or 0)
        succs = int(row.get("success_count") or 0)
        if fails < self.avoid_fail_threshold or succs != 0:
            return False, ""
        expires = row.get("expires")
        if expires is None:
            return True, f"fail_count={fails}_until_expiry"
        now_utc = self._now_utc()
        exp_utc = _valid_utc_epoch(expires)
        if exp_utc is not None:
            max_reasonable = now_utc + max(self.avoid_duration_sec, 0.0) + 300.0
            if exp_utc <= max_reasonable:
                if now_utc < exp_utc:
                    return True, f"fail_count={fails}_until_expiry"
                return False, ""
            last_utc = _parse_utc_iso(row.get("last_seen"))
            if last_utc is not None and _UTC_EPOCH_FLOOR <= last_utc <= now_utc + 300.0:
                if now_utc < (last_utc + self.avoid_duration_sec):
                    return True, f"fail_count={fails}_until_expiry"
            return False, ""
        # Legacy monotonic or ambiguous expires: never compare against current clock or extend blindly
        last_utc = _parse_utc_iso(row.get("last_seen"))
        if last_utc is not None and _UTC_EPOCH_FLOOR <= last_utc <= now_utc + 300.0:
            if now_utc < (last_utc + self.avoid_duration_sec):
                return True, f"fail_count={fails}_until_expiry"
        return False, ""

    def action_bonus(self, context_key: str, action: str) -> float:
        row = self.db.get_lesson(context_key, action)
        if not row:
            return 0.0
        succs = int(row.get("success_count") or 0)
        fails = int(row.get("fail_count") or 0)
        return float(succs - fails)

    def choose_action(
        self,
        context_key: str,
        candidates: list[str],
        *,
        in_danger: bool = False,
        low_hp: bool = False,
    ) -> Optional[str]:
        if not candidates:
            return None
        allowed: list[str] = []
        for cand in candidates:
            avoid, _ = self.should_avoid(context_key, cand)
            if not avoid:
                allowed.append(cand)
        if not allowed:
            # All candidates avoided in this exact context; pick least failed if forced
            pool = list(candidates)
        else:
            pool = allowed

        tested: list[tuple[float, str]] = []
        untested: list[str] = []
        for cand in pool:
            row = self.db.get_lesson(context_key, cand)
            if row is None:
                untested.append(cand)
            else:
                succ = int(row.get("success_count") or 0)
                fail = int(row.get("fail_count") or 0)
                score = (succ * 2.0) - (fail * 1.5)
                tested.append((score, cand))

        if untested and not in_danger and not low_hp:
            if not tested or self._rng.random() < self.explore_alt_prob:
                return untested[0]

        if tested:
            tested.sort(key=lambda x: -x[0])
            return tested[0][1]
        return pool[0]

    def record_outcome(
        self,
        context_key: str,
        action: str,
        outcome: str,
        *,
        success: bool,
        adjustment: Optional[str] = None,
    ) -> dict[str, Any]:
        now_utc = self._now_utc()
        expires = None if success else (now_utc + self.avoid_duration_sec)
        row = self.db.record_lesson_outcome(
            context_key=context_key,
            action=action,
            outcome=outcome,
            success=success,
            adjustment=adjustment,
            expires=expires,
        )
        tag = "ok" if success else f"avoid_after_{self.avoid_fail_threshold}_fails"
        self.last_lesson = f"{action}: {outcome} ({tag}, s={row.get('success_count', 0)}/f={row.get('fail_count', 0)})"
        return row

    def match_fix_rule(self, failure_text: str) -> Optional[dict[str, Any]]:
        low = strip_ansi(failure_text or "").strip().lower()
        if not low:
            return None
        for rule in self.db.get_fix_rules(active_only=True):
            pat = str(rule.get("trigger_pattern") or "").strip().lower()
            if not pat:
                continue
            if pat in low:
                return rule
            # Friendly aliases for common SMAUG variants
            if pat == "you do not see that here" and "you don't see" in low:
                return rule
            if pat == "they aren't here" and any(x in low for x in ("nobody here", "not here")):
                return rule
            if pat == "alas, you cannot go that way" and "cannot go that way" in low:
                return rule
            if pat == "you can't carry that" and any(x in low for x in ("can't carry", "cannot carry", "too heavy")):
                return rule
        return None

    def apply_fix(
        self,
        failure_text: str,
        *,
        context: Optional[dict[str, Any]] = None,
    ) -> Optional[dict[str, Any]]:
        rule = self.match_fix_rule(failure_text)
        if rule is None:
            safe_fail = scrub_log_text(strip_ansi(failure_text))[:200]
            self._unresolved.append(
                {
                    "text": safe_fail,
                    "context": dict(context or {}),
                    "ts": self._clock(),
                }
            )
            self.write_fixes_report()
            return None

        ctx = context or {}
        action_name = str(rule["fix_action"])
        result: dict[str, Any] = {
            "rule_id": rule["rule_id"],
            "fix_action": action_name,
            "applied": True,
            "worked": False,
        }

        if action_name == "try_next_item_keyword":
            cands = list(ctx.get("keyword_candidates") or [])
            failed_kw = str(ctx.get("failed_keyword") or "").strip().lower()
            remaining = [k for k in cands if k.lower() != failed_kw]
            if remaining:
                result["next_keyword"] = remaining[0]
                result["worked"] = True
            else:
                result["next_keyword"] = None
                result["worked"] = False

        elif action_name == "mark_exit_blocked_and_reroute":
            rk = ctx.get("room_key")
            direction = ctx.get("direction")
            if rk and direction:
                self.db.upsert_room_exit(
                    from_room_key=str(rk),
                    direction=str(direction),
                    blocked_reason="Alas, you cannot go that way.",
                )
                result["blocked_exit"] = (rk, direction)
                result["worked"] = True
            else:
                result["worked"] = True

        elif action_name == "rescan_room_and_pick_another_target":
            self.db.set_class_kv("active_hunt_target", None)
            self.db.set_class_kv("active_hunt_keyword", None)
            result["needs_rescan"] = True
            result["worked"] = True

        elif action_name == "mark_scroll_unusable":
            item_key = ctx.get("item_key")
            char_name = str(ctx.get("char_name") or self.db.get_character_state().get("char_name") or "Player")
            if item_key:
                self.db.record_scroll_requirement(
                    item_key=str(item_key),
                    item_name=str(ctx.get("item_name") or item_key),
                    character_name=char_name,
                    min_int_seen=ctx.get("min_int"),
                    result="too_complex",
                    raw_text="too_complex_fix_rule",
                )
            result["scroll_unusable"] = True
            result["worked"] = True

        elif action_name == "drop_or_store_excess":
            self.db.set_kv("carry_relief_needed", True)
            result["carry_relief_needed"] = True
            result["worked"] = True

        elif action_name == "tolerant_prompt_parse":
            self.db.set_kv("tolerant_prompt_mode", True)
            result["tolerant_prompt"] = True
            result["worked"] = True

        else:
            result["worked"] = bool(ctx.get("worked", True))

        updated_rule = self.db.record_fix_rule_outcome(
            rule["rule_id"],
            worked=bool(result["worked"]),
            promote_successes=self.promote_successes,
            demote_failures=self.demote_failures,
        )
        result["rule_state"] = updated_rule
        safe_fail = scrub_log_text(strip_ansi(failure_text))[:140]
        self.last_fix = f"{rule['rule_id']} -> {action_name} ({'worked' if result['worked'] else 'unresolved'})"
        fix_sig = f"{rule['rule_id']}|{action_name}|{bool(result['worked'])}|{result.get('next_keyword')}|{result.get('blocked_exit')}"
        if fix_sig != self._last_logged_fix_sig:
            self._last_logged_fix_sig = fix_sig
            logger.info(
                "[FIX] issue='%s' -> action=%s (%s)",
                safe_fail[:100],
                action_name,
                "worked" if result["worked"] else "unresolved",
            )
        self._fix_history.append(
            {
                "failure": safe_fail,
                "rule_id": rule["rule_id"],
                "fix_action": action_name,
                "worked": bool(result["worked"]),
                "source": rule.get("source"),
            }
        )
        self.write_fixes_report()
        return result

    def record_learned_fix(
        self,
        *,
        rule_id: str,
        trigger_pattern: str,
        fix_action: str,
        worked: bool,
    ) -> dict[str, Any]:
        """Track a candidate learned fix; promotes to active after 2 successes, demotes after 3 failures."""
        existing = self.db.conn.execute(
            "SELECT * FROM fix_rules WHERE rule_id = ?", (rule_id,)
        ).fetchone()
        if not existing:
            self.db.upsert_fix_rule(
                rule_id=rule_id,
                trigger_pattern=trigger_pattern,
                fix_action=fix_action,
                source="learned",
                confidence=0.45,
                active=False,
            )
        updated = self.db.record_fix_rule_outcome(
            rule_id,
            worked=worked,
            promote_successes=self.promote_successes,
            demote_failures=self.demote_failures,
        )
        assert updated is not None
        # Ensure promotion threshold is strictly respected for newly learned rules
        succ = int(updated.get("success_count") or 0)
        fail = int(updated.get("fail_count") or 0)
        if updated.get("source") == "learned":
            if fail >= self.demote_failures:
                self.db.conn.execute(
                    "UPDATE fix_rules SET active = 0 WHERE rule_id = ?", (rule_id,)
                )
                self.db.conn.commit()
                updated["active"] = 0
            elif succ < self.promote_successes:
                self.db.conn.execute(
                    "UPDATE fix_rules SET active = 0 WHERE rule_id = ?", (rule_id,)
                )
                self.db.conn.commit()
                updated["active"] = 0
        self.last_fix = f"{rule_id}: {fix_action} (active={bool(updated.get('active'))}, s={succ}, f={fail})"
        self._fix_history.append(
            {
                "failure": trigger_pattern,
                "rule_id": rule_id,
                "fix_action": fix_action,
                "worked": worked,
                "source": "learned",
                "active": bool(updated.get("active")),
            }
        )
        self.write_fixes_report()
        return updated

    def write_fixes_report(self, path: Optional[str | Path] = None) -> Path:
        out_path = Path(path or self.fixes_report_path)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        rules = self.db.get_fix_rules(active_only=False)
        lines = [
            "DAWN OF DEMISE BOT — AUTOMATIC FIXES REPORT",
            "=" * 54,
            f"Total fix rules: {len(rules)} | Applied events: {len(self._fix_history)} | Unresolved: {len(self._unresolved)}",
            "",
            "--- Rules ---",
        ]
        for r in rules:
            lines.append(
                f"  - [{r['source']}] {r['rule_id']} active={bool(r['active'])} "
                f"trigger='{r['trigger_pattern']}' -> {r['fix_action']} "
                f"(applied={r['applied_count']}, ok={r['success_count']}, fail={r['fail_count']}, conf={r['confidence']})"
            )
        lines.append("")
        lines.append("--- Recent Fix Applications ---")
        for h in self._fix_history[-30:]:
            lines.append(
                f"  * failed='{h['failure']}' -> fix={h['rule_id']} ({h['fix_action']}) | worked={h['worked']}"
            )
        if self._unresolved:
            lines.append("")
            lines.append("--- Unresolved Failures ---")
            for u in self._unresolved[-20:]:
                lines.append(f"  ! {u['text']}")
        out_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return out_path


class ActivePlaySupervisor:
    """Supervises active play, recovery hysteresis & escalation, progress/stalls, and L1->L5 course correction."""

    ALLOWED_ACTIVITIES: frozenset[str] = frozenset(
        {
            "hunting",
            "travelling",
            "exploring",
            "training",
            "shopping",
            "questing",
            "equipping",
            "bootstrap",
            "recovering",
            "blocked",
        }
    )

    def __init__(
        self,
        db: BotDatabase,
        gate: CommandGate,
        *,
        survival: Any = None,
        mapper: Any = None,
        hunting: Any = None,
        equipment: Any = None,
        skills: Any = None,
        quests: Any = None,
        learning: Any = None,
        bootstrap: Any = None,
        combat: Any = None,
        blood: Any = None,
        lesson_engine: Optional[LessonFixEngine] = None,
        config: Optional[BotConfig] = None,
        knowledge: Optional[Any] = None,
        world_intel: Optional[Any] = None,
        clock: Optional[Callable[[], float]] = None,
        wall_clock: Optional[Callable[[], float]] = None,
    ) -> None:
        self.db = db
        self.gate = gate
        self.survival = survival
        self.mapper = mapper
        self.hunting = hunting
        self.equipment = equipment
        self.skills = skills
        self.quests = quests
        self.learning = learning
        self.bootstrap = bootstrap
        self.combat = combat
        self.blood = blood
        self.knowledge = knowledge
        self.world_intel = world_intel
        self.config = config or BotConfig()
        self._monotonic_clock = clock
        self._clock = clock or time.monotonic
        self._wall_clock = wall_clock
        self.lessons = lesson_engine or LessonFixEngine(
            db,
            gate=gate,
            config=self.config,
            clock=clock,
            knowledge=knowledge,
            world_intel=world_intel,
            wall_clock=wall_clock,
        )

        self.mode: str = "ACTIVE"  # 'ACTIVE' | 'RECOVERING' | 'BLOCKED'
        self.activity: str = "exploring"
        self.ladder_level: int = 0
        self.blocked_reason: str = ""
        self.latest_needs_summary: str = "none"
        self._last_logged_sup_fix_sig: Optional[str] = None

        now = self._clock()
        self._last_tick_ts: float = now
        self._last_progress_ts: float = now
        self._last_report_ts: float = now
        self._progress_events: deque[tuple[float, str, float]] = deque(maxlen=500)
        self._last_snapshot: Optional[dict[str, Any]] = None
        self._recent_rooms: deque[str] = deque(maxlen=4)
        self._blocked_area: str = ""

        # Recovery state
        self._recovery_active: bool = False
        self._recovery_start_ts: Optional[float] = None
        self._recovery_last_gain_ts: Optional[float] = None
        self._recovery_last_vitals: Optional[tuple[int, int, int]] = None
        self._recovery_escalation_idx: int = 0

        # Blacklists & approach failure counters
        self._task_blacklist: dict[str, float] = {}
        self._goal_failures: dict[str, int] = {}
        self._decisions: deque[dict[str, Any]] = deque(maxlen=50)
        self._active_seconds: float = 0.0
        self._recovering_seconds: float = 0.0
        self._blocked_seconds: float = 0.0
        self._stall_count: int = 0
        self._changes_made: list[str] = []
        self.integration: Optional[Any] = None

    def _now_utc(self) -> float:
        if self._wall_clock is not None:
            return float(self._wall_clock())
        surv_utc = getattr(self.survival, "_now_utc", None)
        if callable(surv_utc):
            return float(surv_utc())
        if self._monotonic_clock is not None and self._monotonic_clock is not time.monotonic:
            val = float(self._clock())
            return val if val >= _UTC_EPOCH_FLOOR else (_FAKE_UTC_OFFSET + val)
        return float(time.time())

    def _char_level_for_path(self, player_state: Optional[dict[str, Any]] = None) -> Optional[int]:
        st = player_state or self.db.get_character_state()
        raw_lvl = st.get("level")
        return int(raw_lvl) if raw_lvl is not None else None

    def may_wait(self) -> bool:
        """Waiting is strictly permitted ONLY while RECOVERING."""
        return self.mode == "RECOVERING"

    def _is_room_safe_to_rest(self, player_state: dict[str, Any]) -> bool:
        if player_state.get("in_combat"):
            return False
        rk = player_state.get("room_key")
        if not rk:
            return True
        room = self.db.get_room(str(rk))
        if not room:
            return True
        if room.get("dangerous") or room.get("aggro_on_entry"):
            return False
        if self.db.is_room_adjacent_to_danger(str(rk)) is not None:
            # Adjacent to danger: still avoid sleeping blindly if non-safe
            if "yigos" in str(room.get("title") or "").lower():
                return False
        return True

    def _uses_bp(self) -> bool:
        if self.blood is not None and hasattr(self.blood, "uses_blood"):
            return bool(self.blood.uses_blood())
        if self.survival is not None and hasattr(self.survival, "uses_blood_points"):
            return bool(self.survival.uses_blood_points())
        return False

    def evaluate_recovery_needed(self, player_state: dict[str, Any]) -> dict[str, Any]:
        """Check whether vitals require RECOVERING mode (with hysteresis)."""
        hp_cur = player_state.get("hp_cur")
        hp_max = player_state.get("hp_max")
        res_cur = player_state.get("resource_cur")
        res_max = player_state.get("resource_max")
        res_type = str(player_state.get("resource_type") or "mana").lower()
        mv_cur = player_state.get("mv_cur")
        mv_max = player_state.get("mv_max")

        hp_pct = (float(hp_cur) / float(hp_max)) if (hp_cur is not None and hp_max and int(hp_max) > 0) else 1.0
        res_pct = (float(res_cur) / float(res_max)) if (res_cur is not None and res_max and int(res_max) > 0) else 1.0
        mv_pct = (float(mv_cur) / float(mv_max)) if (mv_cur is not None and mv_max and int(mv_max) > 0) else 1.0

        hyst = self.config.recovery_hysteresis_pct if self._recovery_active else 0.0
        hp_thresh = min(0.98, self.config.recovery_hp_pct + hyst)
        res_thresh = min(0.98, self.config.recovery_res_pct + hyst)
        mv_thresh = min(0.98, self.config.recovery_mv_pct + hyst)

        # Blood-point classes follow Survival/Blood rules instead of passive rest
        bp_mode = self._uses_bp() or (res_type == "bp")
        reasons: list[str] = []
        if hp_pct < hp_thresh:
            reasons.append(f"hp={int(hp_pct * 100)}%<{int(hp_thresh * 100)}%")
        if not bp_mode and res_max and int(res_max) > 0 and res_type in ("m", "mana", "psi"):
            if res_pct < res_thresh:
                reasons.append(f"{res_type}={int(res_pct * 100)}%<{int(res_thresh * 100)}%")
        if mv_max and int(mv_max) > 0 and mv_pct < mv_thresh:
            reasons.append(f"mv={int(mv_pct * 100)}%<{int(mv_thresh * 100)}%")

        return {
            "needs_recovery": len(reasons) > 0,
            "reasons": reasons,
            "hp_pct": hp_pct,
            "res_pct": res_pct,
            "mv_pct": mv_pct,
            "safe_room": self._is_room_safe_to_rest(player_state),
        }

    def _snapshot_metrics(self, player_state: dict[str, Any]) -> dict[str, Any]:
        kills = self.db.count_character_class_kills(player_state=player_state)
        rooms = int(
            (self.db.conn.execute("SELECT COUNT(*) AS c FROM rooms").fetchone() or {"c": 0})["c"]
        )
        items = int(
            (self.db.conn.execute("SELECT COUNT(*) AS c FROM items").fetchone() or {"c": 0})["c"]
        )
        char_key = str(player_state.get("char_name") or "").strip().lower()
        class_key = str(player_state.get("class_name") or "").strip().lower()
        quest_columns = {r["name"] for r in self.db.conn.execute("PRAGMA table_info(quest_completion_logs)").fetchall()}
        quests_done = 0
        if char_key and class_key and {"char_key", "class_key"}.issubset(quest_columns):
            quest_row = self.db.conn.execute(
                "SELECT COUNT(*) AS c FROM quest_completion_logs WHERE char_key = ? AND class_key = ?",
                (char_key, class_key),
            ).fetchone()
            quests_done = int(quest_row["c"] or 0) if quest_row else 0
        non_keepalive_cmds = int(
            (
                self.db.conn.execute(
                    "SELECT COUNT(*) AS c FROM command_log WHERE LOWER(command) != 'look'"
                ).fetchone()
                or {"c": 0}
            )["c"]
        )
        return {
            "xp_cur": int(player_state.get("xp_cur") or 0),
            "level": int(player_state.get("level") or 1),
            "kills": kills,
            "rooms": rooms,
            "items": items,
            "quests": quests_done,
            "non_keepalive_cmds": non_keepalive_cmds,
            "room_key": player_state.get("room_key"),
            "char_key": char_key,
            "class_key": class_key,
        }

    def update_progress_meter(self, player_state: dict[str, Any]) -> dict[str, Any]:
        now = self._clock()
        snap = self._snapshot_metrics(player_state)
        progressed = False
        reasons: list[str] = []

        if self._last_snapshot is not None and (
            snap.get("char_key") != self._last_snapshot.get("char_key")
            or snap.get("class_key") != self._last_snapshot.get("class_key")
        ):
            # Never compare a new character/remort class against the previous
            # class's XP, kills, quest totals, or room position.
            self._last_snapshot = None
            self._last_progress_ts = now
            self._recent_rooms.clear()
            self._progress_events.clear()

        if self._last_snapshot is None:
            self._last_snapshot = snap
            self._last_progress_ts = now
            if snap.get("room_key"):
                self._recent_rooms.append(str(snap["room_key"]))
        else:
            prev = self._last_snapshot
            non_move_progress = False
            if snap["xp_cur"] > prev["xp_cur"]:
                delta = snap["xp_cur"] - prev["xp_cur"]
                self._progress_events.append((now, "xp", float(delta)))
                reasons.append(f"+{delta}xp")
                progressed = True
                non_move_progress = True
            if snap["kills"] > prev["kills"]:
                delta = snap["kills"] - prev["kills"]
                self._progress_events.append((now, "kill", float(delta)))
                reasons.append(f"+{delta}kill")
                progressed = True
                non_move_progress = True
            # rooms/items are shared world-catalogue counts, not personal
            # character progress; room movement is tracked separately below.
            if snap["level"] > prev["level"]:
                self._progress_events.append((now, "level", float(snap["level"] - prev["level"])))
                reasons.append(f"level={snap['level']}")
                progressed = True
                non_move_progress = True
            if snap["quests"] > prev["quests"]:
                self._progress_events.append((now, "quest", float(snap["quests"] - prev["quests"])))
                reasons.append("quest_step")
                progressed = True
                non_move_progress = True
            if non_move_progress:
                self._recent_rooms.clear()
                if snap.get("room_key"):
                    self._recent_rooms.append(str(snap["room_key"]))
            elif snap["room_key"] and snap["room_key"] != prev.get("room_key"):
                rk_str = str(snap["room_key"])
                if rk_str not in self._recent_rooms:
                    self._progress_events.append((now, "move", 1.0))
                    reasons.append("moved")
                    progressed = True
                    self._recent_rooms.append(rk_str)
            if snap["non_keepalive_cmds"] > prev["non_keepalive_cmds"] and not progressed:
                # Track non-keepalive command engagement only when it also moved/killed/etc.
                pass

            if progressed:
                self._last_progress_ts = now
            self._last_snapshot = snap

        cutoff = now - self.config.progress_window_sec
        while self._progress_events and self._progress_events[0][0] < cutoff:
            self._progress_events.popleft()

        since = max(0.0, now - self._last_progress_ts)
        stalled = (self.mode != "RECOVERING") and (since >= self.config.stall_timeout_sec)
        return {
            "progressed": progressed,
            "reasons": reasons,
            "time_since_last_progress": round(since, 1),
            "stalled": stalled,
            "window_events": len(self._progress_events),
        }

    def _accumulate_mode_time(self) -> None:
        now = self._clock()
        dt = max(0.0, now - self._last_tick_ts)
        self._last_tick_ts = now
        if self.mode == "RECOVERING":
            self._recovering_seconds += dt
        elif self.mode == "BLOCKED":
            self._blocked_seconds += dt
        else:
            self._active_seconds += dt

    @staticmethod
    def map_task_to_activity(task_type: str, metadata: Optional[dict[str, Any]] = None) -> tuple[str, str]:
        t = (task_type or "").lower()
        meta = metadata or {}
        act = str(meta.get("action") or "").lower()
        if t in ("rest",):
            return "RECOVERING", "recovering"
        if t == "bootstrap":
            return "ACTIVE", "bootstrap"
        if t == "hunting":
            return "ACTIVE", "hunting"
        if t == "training":
            return "ACTIVE", "training"
        if t == "quest":
            return "ACTIVE", "questing"
        if t in ("equipment", "gear_run"):
            return "ACTIVE", "equipping"
        if t in ("supplies_restock", "survey"):
            return "ACTIVE", "shopping" if ("shop" in act or t == "supplies_restock") else "exploring"
        if t == "travel":
            return "ACTIVE", "exploring" if act == "explore" else "travelling"
        if t in ("corpse_recovery", "roaming_retreat", "bp_refill", "hunger", "thirst"):
            return "ACTIVE", "travelling"
        return "ACTIVE", "exploring"

    def _now_utc(self) -> float:
        if self._wall_clock is not None:
            return float(self._wall_clock())
        if self._monotonic_clock is None or self._monotonic_clock is time.monotonic:
            return float(time.time())
        val = float(self._clock())
        if val >= _UTC_EPOCH_FLOOR:
            return val
        return _FAKE_UTC_OFFSET + val

    def record_decision(
        self,
        *,
        mode: Optional[str] = None,
        activity: Optional[str] = None,
        ladder_level: Optional[int] = None,
        reason: str = "",
        lesson: Optional[str] = None,
        fix_applied: Optional[str] = None,
    ) -> None:
        ts_utc = self._now_utc()
        m = mode or self.mode
        a = activity or self.activity
        ll = self.ladder_level if ladder_level is None else int(ladder_level)
        les = lesson or self.lessons.last_lesson
        fx = fix_applied or self.lessons.last_fix
        entry = {
            "ts": round(ts_utc, 2),
            "mode": m,
            "activity": a,
            "ladder_level": ll,
            "reason": reason,
            "lesson": les,
            "fix": fx,
        }
        self._decisions.append(entry)
        self.db.record_supervisor_event(
            ts=ts_utc,
            mode=m,
            activity=a,
            ladder_level=ll,
            reason=reason,
            lesson=les,
            fix_applied=fx,
        )

    def blacklist_task(self, task_key: str, duration_sec: Optional[float] = None) -> None:
        dur = float(duration_sec if duration_sec is not None else self.config.task_blacklist_duration_sec)
        self._task_blacklist[task_key] = self._clock() + dur

    def is_task_blacklisted(self, task_key: str) -> bool:
        now = self._clock()
        exp = self._task_blacklist.get(task_key)
        if exp is None:
            return False
        if now >= exp:
            self._task_blacklist.pop(task_key, None)
            return False
        return True

    def reset_recovery(self) -> None:
        self._recovery_active = False
        self._recovery_start_ts = None
        self._recovery_last_gain_ts = None
        self._recovery_last_vitals = None
        self._recovery_escalation_idx = 0

    def reset_transient_state(self) -> None:
        """Reset transient supervisor mode/snapshot/blacklist caches across session switches."""
        self.mode = "ACTIVE"
        self.activity = "exploring"
        self.ladder_level = 0
        self.blocked_reason = ""
        self._blocked_area = ""
        self.latest_needs_summary = "none"
        self._last_logged_sup_fix_sig = None
        self._last_snapshot = None
        self._recent_rooms.clear()
        self._progress_events.clear()
        self._task_blacklist.clear()
        self._goal_failures.clear()
        self._decisions.clear()
        now = self._clock()
        self._last_tick_ts = now
        self._last_progress_ts = now
        self.reset_recovery()

    async def run_recovery_cycle(self, player_state: dict[str, Any]) -> dict[str, Any]:
        """Execute safe-room recovery, preferring fast regen spots & escalating after 90s of no gain."""
        now = self._clock()
        rec_eval = self.evaluate_recovery_needed(player_state)
        if not rec_eval["needs_recovery"]:
            try:
                await self.gate.send("stand", cooldown_key="supervisor:stand", respect_cooldown=False)
            except FailedActionError:
                pass
            self.reset_recovery()
            self.mode = "ACTIVE"
            return {"mode": "ACTIVE", "action": "stand", "recovered": True}

        vitals = (
            int(player_state.get("hp_cur") or 0),
            int(player_state.get("resource_cur") or 0),
            int(player_state.get("mv_cur") or 0),
        )
        if not self._recovery_active:
            self._recovery_active = True
            self._recovery_start_ts = now
            self._recovery_last_gain_ts = now
            self._recovery_last_vitals = vitals
            self._recovery_escalation_idx = 0
        else:
            prev_v = self._recovery_last_vitals or vitals
            if vitals[0] > prev_v[0] or vitals[1] > prev_v[1] or vitals[2] > prev_v[2]:
                self._recovery_last_gain_ts = now
            self._recovery_last_vitals = vitals

        self.mode = "RECOVERING"
        self.activity = "recovering"

        # Never rest/sleep in an unsafe room
        if not rec_eval["safe_room"]:
            if self.survival is not None and hasattr(self.survival, "attempt_recall_escape"):
                await self.survival.attempt_recall_escape(
                    cooldown_key="supervisor:unsafe_recall",
                    mapper=self.mapper,
                )
            else:
                try:
                    await self.gate.send("recall", cooldown_key="supervisor:unsafe_recall", respect_cooldown=False)
                except FailedActionError:
                    pass
            return {"mode": "RECOVERING", "action": "recall_to_safe_room", "escalated": False}

        # Prefer known fast regen spot (from help / observed) if nearby
        if self.survival is not None and hasattr(self.survival, "find_best_regen_room"):
            best_regen = self.survival.find_best_regen_room(
                player_state.get("room_key"),
                resource_type=str(player_state.get("resource_type") or "mana"),
                max_steps=6,
            )
            if best_regen and best_regen.get("steps", 0) > 0 and self.mapper is not None:
                for d, nxt in best_regen["path"]:
                    await self.mapper.step_move(d, expected_to_key=nxt)

        no_gain_elapsed = now - (self._recovery_last_gain_ts or now)
        if no_gain_elapsed >= self.config.recovery_no_gain_escalate_sec:
            esc = await self._escalate_stalled_recovery(player_state)
            self._recovery_last_gain_ts = now
            return esc

        max_dur_elapsed = now - (self._recovery_start_ts or now)
        if max_dur_elapsed >= self.config.recovery_max_duration_sec:
            esc = await self._escalate_stalled_recovery(player_state)
            self._recovery_start_ts = now
            return esc

        if self.survival is not None and hasattr(self.survival, "rest_for_next_fight"):
            r_res = await self.survival.rest_for_next_fight(mapper=self.mapper)
            return {"mode": "RECOVERING", "action": "rest", "detail": r_res, "escalated": False}

        try:
            await self.gate.send("rest", cooldown_key="supervisor:rest", respect_cooldown=False)
        except FailedActionError:
            pass
        return {"mode": "RECOVERING", "action": "rest", "escalated": False}

    async def _escalate_stalled_recovery(self, player_state: dict[str, Any]) -> dict[str, Any]:
        """Escalate when regen doesn't rise for 90s: other regen -> recall -> eat/drink -> potion/scroll."""
        idx = self._recovery_escalation_idx
        self._recovery_escalation_idx += 1
        step_name = ("other_regen_source", "recall_hub", "eat_drink", "healing_consumable")[min(idx, 3)]
        self._changes_made.append(f"recovery_escalation:{step_name}")
        fix_sig = f"recovery_esc|{step_name}|{idx}"
        if fix_sig != self._last_logged_sup_fix_sig:
            self._last_logged_sup_fix_sig = fix_sig
            logger.info(
                "[FIX] issue='recovery_no_gain_%ds' -> action=%s",
                int(self.config.recovery_no_gain_escalate_sec),
                step_name,
            )
        self.record_decision(
            mode="RECOVERING",
            activity="recovering",
            reason=f"no_regen_gain_{int(self.config.recovery_no_gain_escalate_sec)}s -> {step_name}",
        )

        if step_name == "other_regen_source":
            moved = False
            if self.survival is not None and hasattr(self.survival, "find_best_regen_room") and self.mapper is not None:
                rooms = self.db.get_regen_rooms()
                cur_key = player_state.get("room_key")
                char_lvl = self._char_level_for_path(player_state)
                now_utc = self._now_utc()
                for rr in rooms:
                    rk = rr.get("room_key")
                    if rk and rk != cur_key and not str(rk).startswith("help::"):
                        p = find_shortest_path(
                            self.db,
                            str(cur_key),
                            str(rk),
                            avoid_dangerous=True,
                            char_level=char_lvl,
                            now_utc=now_utc,
                        )
                        if p:
                            for d, nxt in p:
                                ok_m, _ = await self.mapper.step_move(d, expected_to_key=nxt)
                                if not ok_m:
                                    break
                            moved = True
                            break
            if not moved:
                try:
                    await self.gate.send("sleep", cooldown_key="supervisor:esc_sleep", respect_cooldown=False)
                except FailedActionError:
                    pass
            return {"mode": "RECOVERING", "action": step_name, "escalated": True, "moved": moved}

        if step_name == "recall_hub":
            if self.survival is not None and hasattr(self.survival, "attempt_recall_escape"):
                await self.survival.attempt_recall_escape(
                    cooldown_key="supervisor:esc_recall",
                    mapper=self.mapper,
                )
            else:
                try:
                    await self.gate.send("recall", cooldown_key="supervisor:esc_recall", respect_cooldown=False)
                except FailedActionError:
                    pass
            return {"mode": "RECOVERING", "action": step_name, "escalated": True}

        if step_name == "eat_drink":
            if self.survival is not None:
                try:
                    await self.survival.satisfy_hunger()
                except Exception:
                    pass
                try:
                    await self.survival.satisfy_thirst()
                except Exception:
                    pass
            return {"mode": "RECOVERING", "action": step_name, "escalated": True}

        # healing_consumable: identified healing potion or non-complex scroll
        rows = self.db.get_all_consumables(include_empty=False, role="healing")
        used_cmd: Optional[str] = None
        char_name = str(player_state.get("char_name") or "Player")
        for r in rows:
            if not r.get("identified"):
                continue
            itype = str(r.get("item_type") or "").lower()
            kw = str(r.get("keyword") or r.get("item_name") or "potion").split()[-1]
            if itype == "scroll":
                req = self.db.get_scroll_requirement(r["item_key"], char_name)
                if req and req.get("result") == "too_complex":
                    continue
                cmd = f"recite {kw}"
            else:
                cmd = f"quaff {kw}"
            try:
                cres = await self.gate.send(cmd, cooldown_key=f"supervisor:esc_heal:{kw}", respect_cooldown=False)
                if cres.outcome == "ok":
                    self.db.decrement_consumable(r["item_key"], 1)
                    used_cmd = cmd
                    break
            except FailedActionError as exc:
                self.lessons.apply_fix(
                    str(exc),
                    context={"item_key": r.get("item_key"), "char_name": char_name},
                )
        return {"mode": "RECOVERING", "action": step_name, "escalated": True, "command": used_cmd}

    async def run_course_correction_ladder(
        self,
        player_state: dict[str, Any],
        *,
        trigger_reason: str = "stall_or_no_task",
        failed_task: Optional[str] = None,
    ) -> dict[str, Any]:
        """Walk L1 -> L5 course-correction ladder; never idle silently."""
        self.ladder_level = (self.ladder_level % 5) + 1
        lvl = self.ladder_level
        self._stall_count += 1
        fix_sig = f"ladder|L{lvl}|{trigger_reason}|{failed_task}"
        if fix_sig != self._last_logged_sup_fix_sig:
            self._last_logged_sup_fix_sig = fix_sig
            logger.info(
                "[FIX] issue='%s' -> action=ladder_L%d",
                scrub_log_text(trigger_reason)[:100],
                lvl,
            )
        self.record_decision(
            mode=self.mode,
            activity=self.activity,
            ladder_level=lvl,
            reason=f"{trigger_reason} -> L{lvl}",
        )

        # L1: Re-read state and reconcile room & prompt
        if lvl == 1:
            for cmd in ("look", "score", "equipment", "inventory"):
                try:
                    await self.gate.send(cmd, cooldown_key=f"supervisor:L1:{cmd}", respect_cooldown=False)
                except FailedActionError:
                    pass
            if self.mapper is not None and hasattr(self.mapper, "sync_current_room"):
                try:
                    await self.mapper.sync_current_room()
                except Exception:
                    pass
            self.mode = "ACTIVE"
            self.activity = "exploring"
            self._blocked_area = ""
            self._changes_made.append(f"L1:reread_state({trigger_reason})")
            return {"ladder_level": 1, "action": "reread_state", "mode": self.mode}

        # L2: Re-plan with failing task blacklisted for 10 minutes
        if lvl == 2:
            if failed_task:
                self.blacklist_task(failed_task, self.config.task_blacklist_duration_sec)
                self._changes_made.append(f"L2:blacklist({failed_task})")
            else:
                self._changes_made.append("L2:replan")
            if self.mapper is not None and hasattr(self.mapper, "explore"):
                try:
                    await self.mapper.explore(max_steps=1)
                except Exception:
                    pass
            self.mode = "ACTIVE"
            self.activity = "exploring"
            return {"ladder_level": 2, "action": "blacklist_and_replan", "blacklisted": failed_task}

        # L3: Default activity ladder: starter flow -> equip -> hunt room -> move to mob room -> explore -> known area
        if lvl == 3:
            if self.bootstrap is not None and self.bootstrap.should_run(player_state):
                b_res = await self.bootstrap.run_next_step()
                self.mode = "ACTIVE"
                self.activity = "bootstrap"
                self._changes_made.append("L3:bootstrap")
                return {"ladder_level": 3, "action": "bootstrap", "detail": b_res}

            if self.equipment is not None and self.db.get_kv("carry_relief_needed"):
                c_res = await self.equipment.manage_carry_and_weight(mapper=self.mapper)
                self.mode = "ACTIVE"
                self.activity = "equipping"
                self._changes_made.append("L3:equip_carry")
                return {"ladder_level": 3, "action": "equip", "detail": c_res}

            if self.hunting is not None:
                pick = await self.hunting.pick_target(player_state)
                if pick.get("found"):
                    self.mode = "ACTIVE"
                    self.activity = "hunting"
                    self._changes_made.append(f"L3:hunt({pick['mob_name']})")
                    return {"ladder_level": 3, "action": "hunt_room", "target": pick["mob_name"]}
                dest = pick.get("destination")
                if dest and dest.get("path") and self.mapper is not None:
                    for d, nxt in dest["path"][:3]:
                        ok_m, _ = await self.mapper.step_move(d, expected_to_key=nxt)
                        if not ok_m:
                            break
                    self.mode = "ACTIVE"
                    self.activity = "travelling"
                    self._changes_made.append(f"L3:move_to_mobs({dest['room_key']})")
                    return {"ladder_level": 3, "action": "move_to_mob_room", "dest": dest}

            if self.mapper is not None and hasattr(self.mapper, "explore"):
                steps = await self.mapper.explore(max_steps=1)
                if steps and steps > 0:
                    self.mode = "ACTIVE"
                    self.activity = "exploring"
                    self._changes_made.append("L3:explore")
                    return {"ladder_level": 3, "action": "explore_exits", "steps": steps}

            # Known hunting area travel fallback
            self.mode = "ACTIVE"
            self.activity = "travelling"
            self._changes_made.append("L3:travel_hunting_area")
            return {"ladder_level": 3, "action": "travel_known_hunting_area"}

        # L4: Change strategy (area / target / approach) after repeated failures
        if lvl == 4:
            self.db.set_class_kv("active_hunt_target", None)
            self.db.set_class_kv("active_hunt_keyword", None)
            new_area = None
            cur_area = str(player_state.get("room_area") or "").strip().lower()
            rows = self.db.conn.execute(
                "SELECT area FROM area_ladder WHERE LOWER(area) != ? ORDER BY min_level ASC",
                (cur_area,),
            ).fetchall()
            for r in rows:
                cand_area = str(r["area"])
                if not self.is_task_blacklisted(f"area:{cand_area.lower()}"):
                    new_area = cand_area
                    self.blacklist_task(f"area:{cur_area}", self.config.task_blacklist_duration_sec)
                    break
            self.mode = "ACTIVE"
            self.activity = "travelling"
            self._changes_made.append(f"L4:switch_strategy(area={new_area or 'alternate'})")
            return {"ladder_level": 4, "action": "switch_strategy", "target_area": new_area}

        # L5: Safe fallback — recall to hub, write report, expose clear reason
        if self.survival is not None and hasattr(self.survival, "attempt_recall_escape"):
            await self.survival.attempt_recall_escape(
                cooldown_key="supervisor:L5:recall",
                mapper=self.mapper,
            )
        else:
            try:
                await self.gate.send("recall", cooldown_key="supervisor:L5:recall", respect_cooldown=False)
            except FailedActionError:
                pass
        st_after = self.db.get_character_state()
        self._blocked_area = str(st_after.get("room_area") or "").strip().lower()
        self.mode = "BLOCKED"
        self.activity = "blocked"
        self.blocked_reason = f"L5_safe_fallback:{trigger_reason}"
        self._changes_made.append(f"L5:recall_hub_and_report({trigger_reason})")
        self.write_supervisor_report(reason=self.blocked_reason)
        return {"ladder_level": 5, "action": "safe_fallback_recall", "mode": "BLOCKED", "reason": self.blocked_reason}

    def record_goal_failure(self, goal_key: str) -> int:
        cnt = self._goal_failures.get(goal_key, 0) + 1
        self._goal_failures[goal_key] = cnt
        if cnt >= 3:
            self.blacklist_task(goal_key)
        return cnt

    def format_why_summary(self, limit: int = 10) -> str:
        """Build human-readable `#botwhy` summary of last 10 decisions and lessons."""
        decs = list(self._decisions)[-limit:]
        recent_lessons = self.db.get_recent_lessons(limit=limit)
        lines = [
            f"MODE={self.mode} | activity={self.activity} | ladder=L{self.ladder_level} | stalled_count={self._stall_count}",
            f"Needs: {self.latest_needs_summary}",
            f"Last decision/lesson: {self.lessons.last_lesson} | Last fix: {self.lessons.last_fix}",
            f"Last {len(decs)} decisions:",
        ]
        for idx, d in enumerate(reversed(decs), start=1):
            lines.append(
                f"  {idx}. [{d['mode']}:{d['activity']} L{d['ladder_level']}] {d['reason']} | lesson={d['lesson']}"
            )
        lines.append(f"Last {len(recent_lessons)} lessons:")
        for idx, l in enumerate(recent_lessons, start=1):
            lines.append(
                f"  {idx}. {l['context_key']} :: {l['action']} -> {l['outcome']} (ok={l['success_count']}, fail={l['fail_count']})"
            )
        return "\n".join(lines)

    def get_why_payload(self, limit: int = 10) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "activity": self.activity,
            "ladder_level": self.ladder_level,
            "needs_summary": self.latest_needs_summary,
            "last_lesson": self.lessons.last_lesson,
            "last_fix": self.lessons.last_fix,
            "decisions": list(self._decisions)[-limit:],
            "lessons": self.db.get_recent_lessons(limit=limit),
            "summary": self.format_why_summary(limit=limit),
        }

    def status_fields(self) -> dict[str, Any]:
        now = self._clock()
        since = round(max(0.0, now - self._last_progress_ts), 1)
        return {
            "mode": self.mode,
            "activity": self.activity,
            "time_since_last_progress": since,
            "ladder_level": self.ladder_level,
            "needs_summary": self.latest_needs_summary,
            "last_lesson": self.lessons.last_lesson,
            "last_fix": self.lessons.last_fix,
            "stalled": (self.mode != "RECOVERING") and (since >= self.config.stall_timeout_sec),
        }

    def write_supervisor_report(
        self,
        *,
        path: Optional[str | Path] = None,
        reason: str = "periodic",
    ) -> Path:
        out_path = Path(path or self.config.supervisor_report_path)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        total = max(0.001, self._active_seconds + self._recovering_seconds + self._blocked_seconds)
        non_rec = max(0.001, self._active_seconds + self._blocked_seconds)
        active_pct = (self._active_seconds / non_rec) * 100.0
        lines = [
            "DAWN OF DEMISE BOT — SUPERVISOR REPORT",
            "=" * 54,
            f"Trigger: {reason}",
            f"Current Mode: {self.mode} | Activity: {self.activity} | Ladder: L{self.ladder_level}",
            f"Active time: {self._active_seconds:.1f}s ({active_pct:.1f}% of non-recovering time)",
            f"Recovering time: {self._recovering_seconds:.1f}s | Blocked time: {self._blocked_seconds:.1f}s | Total: {total:.1f}s",
            f"Stalls handled: {self._stall_count}",
            f"Last lesson: {self.lessons.last_lesson}",
            f"Last fix: {self.lessons.last_fix}",
            "",
            "--- Changes / Course Corrections ---",
        ]
        for chg in (self._changes_made[-30:] or ["(none)"]):
            lines.append(f"  * {chg}")
        lines.append("")
        lines.append(self.format_why_summary(limit=10))
        out_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return out_path

    def maybe_write_periodic_report(self) -> Optional[Path]:
        now = self._clock()
        if (now - self._last_report_ts) >= self.config.supervisor_report_interval_sec:
            self._last_report_ts = now
            return self.write_supervisor_report(reason="15m_interval")
        return None
