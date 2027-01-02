"""Autonomous Bot Orchestrator for Dawn of Demise (Python 3.10+ stdlib only).

PUBLIC METHODS WIRED ACROSS EXISTING MODULES:
- survival (SurvivalPlanner):
    - corpse_time_remaining()
    - recover_corpse(death_room_key, recall_room_key, mapper=...)
    - needs_early_bp_refill()
    - refill_bp_early(target_mob=...)
    - satisfy_hunger(...)
    - satisfy_thirst(...)
    - check_alignment_in_range()
- combat (CombatEngine):
    - should_flee()
    - run_combat_step(target_keyword, actions)
    - detect_xp_penalty(mob_name, xp_gained)
    - run_variety_cycle(...)
    - feed_line(raw_ansi, is_prompt_hint=...)
    - ensure_flee_helps_read()
- skills (SkillsManager):
    - get_untrained_unlocked_skills()
    - train_unlocked_skills(mapper=...)
    - build_combat_rotation()
    - record_post_fight(...)
- equipment (EquipmentManager):
    - parse_inventory_output(lines)
    - manage_carry_and_weight(mapper=...)
    - identify_item(item_keyword, ...)
    - equip_if_upgrade(item_keyword, item_or_key)
    - refresh_want_list()
    - can_carry_more()
- mapper (WorldMapper):
    - sync_current_room(current_area=...)
    - step_move(direction, expected_to_key=...)
    - explore(max_steps=...)
- catalogue (CatalogueManager):
    - inspect_mob_consider(mob_keyword, mob_name)
    - identify_or_inspect_item(item_keyword, ...)
    - catalogue_shop(shopkeeper, room_key=...)
    - process_game_lines(lines, ...)
- planner (TaskPlanner):
    - plan_next_task(player_state)
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from collections import deque
from typing import Any, Awaitable, Callable, Optional

from dod_bot_pkg.command_gate import CommandGate, FailedActionError
from dod_bot_pkg.config import scrub_log_text
from dod_bot_pkg.db import BotDatabase
from dod_bot_pkg.login import LoginManager

logger = logging.getLogger("dod_orchestrator")

EmitStatusFn = Callable[[dict[str, Any]], Awaitable[None]]


class BotOrchestrator:
    """Main decision loop coordinator enforcing priority, #botstop, stuck recovery, and status pushes."""

    def __init__(
        self,
        *,
        db: BotDatabase,
        gate: CommandGate,
        survival: Any,
        combat: Any,
        skills: Any,
        equipment: Any,
        mapper: Any,
        catalogue: Any,
        planner: Any,
        quests: Optional[Any] = None,
        learning: Optional[Any] = None,
        login: Optional[LoginManager] = None,
        crawler: Optional[Any] = None,
        bosses: Optional[Any] = None,
        blood: Optional[Any] = None,
        supplies: Optional[Any] = None,
        bootstrap: Optional[Any] = None,
        ladder: Optional[Any] = None,
        knat_survey: Optional[Any] = None,
        hunting: Optional[Any] = None,
        supervisor: Optional[Any] = None,
        run_analyzer: Optional[Any] = None,
        area_readiness: Optional[Any] = None,
        self_improver: Optional[Any] = None,
        mastery: Optional[Any] = None,
        knowledge: Optional[Any] = None,
        world_intel: Optional[Any] = None,
        emit_status: Optional[EmitStatusFn] = None,
        is_stopped: Optional[Callable[[], bool]] = None,
        diagnostics_provider: Optional[Callable[[], dict[str, Any]]] = None,
        clock: Optional[Callable[[], float]] = None,
        wall_clock: Optional[Callable[[], float]] = None,
        stuck_timeout_sec: float = 300.0,
        status_interval_sec: float = 1.0,
        loop_tick_sec: float = 0.05,
        idle_keepalive_sec: float = 240.0,
        affects_sync_interval_sec: float = 120.0,
        crawl_step_interval_sec: float = 15.0,
    ) -> None:
        self.db = db
        self.gate = gate
        self.survival = survival
        self.combat = combat
        self.skills = skills
        self.equipment = equipment
        self.mapper = mapper
        self.catalogue = catalogue
        self.planner = planner
        if (
            bootstrap is not None
            and planner is not None
            and hasattr(planner, "bootstrap")
            and getattr(planner, "bootstrap", None) is None
        ):
            planner.bootstrap = bootstrap
        self.quests = quests
        self.learning = learning
        self.login = login
        self.crawler = crawler
        self.bosses = bosses
        self.blood = blood
        self.supplies = supplies
        self.bootstrap = bootstrap
        self.ladder = ladder
        self.knat_survey = knat_survey
        self.hunting = hunting
        self.supervisor = supervisor
        self.run_analyzer = run_analyzer
        self.area_readiness = area_readiness
        self.self_improver = self_improver
        self.mastery = mastery
        self.knowledge = knowledge
        self.world_intel = world_intel
        self._emit_status = emit_status
        self._external_is_stopped = is_stopped
        self._diagnostics_provider = diagnostics_provider
        self._monotonic_clock = clock
        self._clock = clock or time.monotonic
        self._wall_clock = wall_clock

        self.stuck_timeout_sec = float(stuck_timeout_sec)
        self.status_interval_sec = float(status_interval_sec)
        self.loop_tick_sec = float(loop_tick_sec)
        self.last_tick_sleep_sec: float = float(loop_tick_sec)
        self.idle_keepalive_sec = float(idle_keepalive_sec)
        self.affects_sync_interval_sec = float(affects_sync_interval_sec)
        self.crawl_step_interval_sec = max(0.0, float(crawl_step_interval_sec))

        self.running: bool = False
        self.kill_switch_active: bool = True
        self.paused_stuck: bool = False
        self.watchdog_paused: bool = False
        self.idle_warning_pending: bool = False
        self.idle_alerts: list[dict[str, Any]] = []
        self.panel_alert: str = ""

        self.current_task: str = "idle"
        self.current_reason: str = "Waiting for #botstart"
        self.last_decision: str = "none"
        self.blocked_reason: str = ""
        self.decision_history: deque[dict[str, Any]] = deque(maxlen=5)
        self._no_task_recovery_idx: int = 0
        self._bootstrap_step_active: bool = False
        self._active_bootstrap_step: Optional[str] = None

        self._stop_event = asyncio.Event()
        self._stop_event.set()
        self._loop_task: Optional[asyncio.Task[None]] = None
        self._status_task: Optional[asyncio.Task[None]] = None

        # Stuck detection & XP/hr telemetry
        now = self._clock()
        self._session_start_ts: float = now
        self._last_keepalive_ts: float = now
        self._last_affects_sync_ts: float = now
        self._last_crawl_step_ts: float = now - self.crawl_step_interval_sec
        self._last_step_end_ts: Optional[float] = None
        self._session_start_xp: Optional[int] = None
        self._session_xp_accumulated: int = 0
        self._last_xp_seen: Optional[int] = None
        self._last_progress_ts: float = now
        self._last_progress_signature: Optional[tuple[Any, Any, Any]] = None
        self._last_status_task_emitted: Optional[str] = None
        self._active_run_signature: Optional[tuple[str, Optional[str], Optional[str]]] = None
        self._last_discovery_sig: Optional[tuple[int, ...]] = None

        self.latest_needs_summary: str = "none"
        self.latest_think_summary: str = "none"
        self._last_logged_state_sig: Optional[tuple[Any, ...]] = None
        self._last_logged_needs_sig: Optional[tuple[Any, ...]] = None
        self._last_logged_goal_sig: Optional[tuple[Any, ...]] = None
        self._last_logged_fix_sig: Optional[str] = None
        self._last_logged_fixes: dict[str, str] = {}
        self._last_no_task_warn_key: Optional[str] = None
        self._last_no_task_warn_ts: float = 0.0
        self._run_loop_sleep_sec: float = float(loop_tick_sec)
        self._last_learn_counts: dict[str, int] = self._snapshot_learn_counts()
        self._last_review_encounter_count: int = 0
        self.live_intel: Optional[Any] = None
        self._active_obj_cm: Optional[Any] = None
        self.integration: Optional[Any] = None

    def reset_transient_state(self) -> None:
        """Reset transient per-character/session planning telemetry across session switches."""
        now = self._clock()
        self.paused_stuck = False
        self.watchdog_paused = False
        self.idle_warning_pending = False
        self.panel_alert = ""
        self.blocked_reason = ""
        self.decision_history.clear()
        self._no_task_recovery_idx = 0
        self._bootstrap_step_active = False
        self._active_bootstrap_step = None
        self._last_progress_signature = None
        self._last_status_task_emitted = None
        self._active_run_signature = None
        self._last_discovery_sig = None
        self._last_logged_state_sig = None
        self._last_logged_needs_sig = None
        self._last_logged_goal_sig = None
        self._last_logged_fix_sig = None
        self._last_logged_fixes.clear()
        self._last_no_task_warn_key = None
        self._last_no_task_warn_ts = 0.0
        self._last_review_encounter_count = 0
        self._last_progress_ts = now

    def _now_utc(self) -> float:
        if self._wall_clock is not None:
            return float(self._wall_clock())
        if self._monotonic_clock is None or self._monotonic_clock is time.monotonic:
            return float(time.time())
        val = float(self._clock())
        if val >= 1_000_000_000.0:
            return val
        return 1_700_000_000.0 + val

    def _discovery_signature(self) -> tuple[int, ...]:
        counts: list[int] = []
        for tbl in (
            "areas",
            "mobs",
            "mob_spawns",
            "items",
            "item_stats",
            "help_topics",
            "shop_items",
            "consumables",
        ):
            row = self.db.conn.execute(f"SELECT COUNT(*) AS c FROM {tbl}").fetchone()
            counts.append(int(row["c"]) if row else 0)
        return tuple(counts)

    _LEARN_TABLES: tuple[tuple[str, str], ...] = (
        ("rooms", "SELECT COALESCE(title, room_key) || CASE WHEN vnum IS NOT NULL THEN ' (#' || vnum || ')' ELSE '' END AS label FROM rooms ORDER BY rowid DESC LIMIT 1"),
        ("mobs", "SELECT name AS label FROM mobs ORDER BY rowid DESC LIMIT 1"),
        ("items", "SELECT name AS label FROM items ORDER BY rowid DESC LIMIT 1"),
        ("item_stats", "SELECT item_key || ' (' || stat_label || '=' || stat_value || ')' AS label FROM item_stats ORDER BY rowid DESC LIMIT 1"),
        ("skills", "SELECT name AS label FROM skills ORDER BY rowid DESC LIMIT 1"),
        ("quests", "SELECT name AS label FROM quests ORDER BY rowid DESC LIMIT 1"),
        ("quest_patterns", "SELECT quest_type AS label FROM quest_patterns ORDER BY rowid DESC LIMIT 1"),
        ("quest_catalog", "SELECT title AS label FROM quest_catalog ORDER BY rowid DESC LIMIT 1"),
    )

    def _snapshot_learn_counts(self) -> dict[str, int]:
        out: dict[str, int] = {}
        for tbl, _ in self._LEARN_TABLES:
            try:
                row = self.db.conn.execute(f"SELECT COUNT(*) AS c FROM {tbl}").fetchone()
                out[tbl] = int(row["c"]) if row else 0
            except Exception:
                out[tbl] = 0
        return out

    def _emit_learn_logs(self) -> None:
        if not self._last_learn_counts:
            self._last_learn_counts = self._snapshot_learn_counts()
            return
        for tbl, latest_sql in self._LEARN_TABLES:
            try:
                row = self.db.conn.execute(f"SELECT COUNT(*) AS c FROM {tbl}").fetchone()
                cnt = int(row["c"]) if row else 0
            except Exception:
                continue
            prev = self._last_learn_counts.get(tbl, cnt)
            if cnt > prev:
                delta = cnt - prev
                label = ""
                try:
                    lrow = self.db.conn.execute(latest_sql).fetchone()
                    if lrow is not None:
                        label = scrub_log_text(str(lrow["label"] or "")).strip()
                except Exception:
                    label = ""
                suffix = f": {label[:100]}" if label else ""
                logger.info("[LEARN] new %s (+%d, total=%d)%s", tbl, delta, cnt, suffix)
            self._last_learn_counts[tbl] = cnt

    def _compute_needs(self, player_state: dict[str, Any]) -> tuple[list[str], list[str], str]:
        if self.planner is not None and hasattr(self.planner, "assess_needs"):
            try:
                assessed = self.planner.assess_needs(player_state)
                if isinstance(assessed, dict):
                    return (
                        list(assessed.get("lacks") or []),
                        list(assessed.get("satisfied") or []),
                        str(assessed.get("summary") or "lack=[none] ok=[none]"),
                    )
            except Exception:
                pass

        lacks: list[str] = []
        satisfied: list[str] = []

        gear: list[dict[str, Any]] = []
        try:
            gear = self.db.get_equipped_gear()
        except Exception:
            gear = []
        slots = {str(g.get("slot") or "").lower() for g in gear}
        has_weapon = bool(slots & {"wield", "main_hand", "weapon", "dual_wield"})
        armor_cnt = sum(1 for g in gear if str(g.get("slot") or "").lower() not in {"wield", "main_hand", "weapon", "dual_wield", "light"})
        if not has_weapon:
            lacks.append("missing_weapon")
        else:
            satisfied.append("weapon")
        if armor_cnt < 2:
            lacks.append("low_armor")
        else:
            satisfied.append("armor")

        try:
            heals = self.db.get_all_consumables(include_empty=False, role="healing")
            heal_charges = sum(max(1, int(h.get("charges") or 1)) for h in heals)
        except Exception:
            heal_charges = 0
        spell_heal_casts = 0
        if self.planner is not None and getattr(self.planner, "area_readiness", None) is not None:
            try:
                spell_heal_casts, _ = self.planner.area_readiness._available_heal_spell_casts(player_state)
            except Exception:
                spell_heal_casts = 0
        if (heal_charges + spell_heal_casts) < 3:
            lacks.append("low_heals")
        else:
            satisfied.append("heals")

        res_type = str(player_state.get("resource_type") or "mana").lower()
        res_cur = player_state.get("resource_cur")
        res_max = player_state.get("resource_max")
        hp_cur = player_state.get("hp_cur")
        hp_max = player_state.get("hp_max")

        uses_bp = (
            bool(self.survival.uses_blood_points())
            if self.survival is not None and hasattr(self.survival, "uses_blood_points")
            else (res_type == "bp")
        )
        hp_low = hp_cur is not None and hp_max and int(hp_max) > 0 and (float(hp_cur) / float(hp_max)) < 0.70
        res_low = (
            res_cur is not None
            and res_max
            and int(res_max) > 0
            and not uses_bp
            and (float(res_cur) / float(res_max)) < 0.30
        )
        if uses_bp and res_cur is not None:
            bp_low = (int(res_cur) <= 15) or (res_max and int(res_max) > 0 and (float(res_cur) / float(res_max)) < 0.40)
            if bp_low:
                lacks.append("low_bp")
            else:
                satisfied.append("bp_ok")
        if hp_low or res_low:
            lacks.append("low_hp_or_res")
        else:
            satisfied.append("vitals_ok")

        prac = int(player_state.get("practice_points") or 0)
        if prac > 0 and self.skills is not None and hasattr(self.skills, "get_untrained_unlocked_skills"):
            try:
                if self.skills.get_untrained_unlocked_skills():
                    lacks.append("pending_training")
            except Exception:
                pass

        try:
            if self.db.get_kv("carry_relief_needed"):
                lacks.append("carry_relief")
        except Exception:
            pass

        if self.survival is not None and hasattr(self.survival, "corpse_time_remaining"):
            try:
                if self.survival.corpse_time_remaining() is not None:
                    lacks.append("corpse_recovery")
            except Exception:
                pass

        lack_txt = ", ".join(lacks) if lacks else "none"
        ok_txt = ", ".join(satisfied) if satisfied else "none"
        return lacks, satisfied, f"lack=[{lack_txt}] ok=[{ok_txt}]"

    @staticmethod
    def _goal_category_label(task_type: str, metadata: Optional[dict[str, Any]] = None) -> str:
        t = (task_type or "").lower()
        meta = metadata or {}
        if t in ("gear_run", "equipment"):
            return "Gear up"
        if t == "quest" or meta.get("quest"):
            return "Questing"
        if t in ("hunting", "travel"):
            return "Leveling"
        if t == "training":
            return "Training"
        if t in ("corpse_recovery", "roaming_retreat", "bp_refill", "hunger", "thirst", "rest", "cast_heal", "recovery"):
            return "Survival"
        if t == "mastery":
            return "Mastery"
        if t == "bootstrap":
            return "Bootstrap"
        if t in ("supplies_restock", "survey"):
            return "Supplies"
        return t.capitalize() or "Idle"

    def _emit_state_and_needs_log(self, player_state: dict[str, Any]) -> None:
        char_name = str(player_state.get("char_name") or "Unknown")
        cls_name = str(player_state.get("class_name") or "?")
        lvl = player_state.get("level")
        hp_cur, hp_max = player_state.get("hp_cur"), player_state.get("hp_max")
        res_cur, res_max = player_state.get("resource_cur"), player_state.get("resource_max")
        res_type = str(player_state.get("resource_type") or "mana")
        mv_cur, mv_max = player_state.get("mv_cur"), player_state.get("mv_max")
        vnum = player_state.get("room_vnum")
        room_title = str(player_state.get("room_title") or "Unknown")
        room_area = str(player_state.get("room_area") or "Unknown")
        in_combat = bool(player_state.get("in_combat"))
        try:
            gear_cnt = len(self.db.get_equipped_gear())
        except Exception:
            gear_cnt = 0

        state_sig = (
            char_name,
            cls_name,
            lvl,
            hp_cur,
            hp_max,
            res_cur,
            res_max,
            res_type,
            mv_cur,
            mv_max,
            vnum,
            room_title,
            room_area,
            gear_cnt,
            in_combat,
        )
        if state_sig != self._last_logged_state_sig:
            self._last_logged_state_sig = state_sig
            lvl_lbl = f"Lv{lvl}" if lvl is not None else "Lv?"
            room_lbl = f"#{vnum} {room_title}" if vnum is not None else room_title
            logger.info(
                "[STATE] %s (%s %s) | HP %s/%s %s %s/%s MV %s/%s | Room: %s (%s) | Gear=%d%s",
                scrub_log_text(char_name),
                scrub_log_text(cls_name),
                lvl_lbl,
                hp_cur if hp_cur is not None else "?",
                hp_max if hp_max is not None else "?",
                res_type,
                res_cur if res_cur is not None else "?",
                res_max if res_max is not None else "?",
                mv_cur if mv_cur is not None else "?",
                mv_max if mv_max is not None else "?",
                scrub_log_text(room_lbl),
                scrub_log_text(room_area),
                gear_cnt,
                " [COMBAT]" if in_combat else "",
            )

        lacks, satisfied, needs_summary = self._compute_needs(player_state)
        self.latest_needs_summary = needs_summary
        if self.supervisor is not None and hasattr(self.supervisor, "latest_needs_summary"):
            self.supervisor.latest_needs_summary = needs_summary
        needs_sig = (tuple(lacks), tuple(satisfied))
        if needs_sig != self._last_logged_needs_sig:
            self._last_logged_needs_sig = needs_sig
            logger.info("[NEEDS] %s", needs_summary)

    def _emit_goal_log(
        self,
        task_type: str,
        reason: str,
        *,
        target: Any = None,
        metadata: Optional[dict[str, Any]] = None,
    ) -> None:
        cat = self._goal_category_label(task_type, metadata)
        safe_reason = scrub_log_text(str(reason or ""))
        tgt_part = f"({scrub_log_text(str(target))})" if target else ""
        goal_txt = f"{cat} -> {task_type}{tgt_part}: {safe_reason}"
        self.latest_think_summary = goal_txt
        goal_sig = (cat, str(task_type), str(target or ""), safe_reason)
        if goal_sig != self._last_logged_goal_sig:
            self._last_logged_goal_sig = goal_sig
            logger.info("[GOAL] %s", goal_txt)

    def _emit_fix_log(self, issue: str, action: str) -> None:
        safe_issue = scrub_log_text(str(issue or ""))[:100]
        safe_action = scrub_log_text(str(action or ""))[:100]
        sig = f"{safe_issue}|{safe_action}"
        if self._last_logged_fixes.get(safe_issue) != safe_action:
            self._last_logged_fixes[safe_issue] = safe_action
            self._last_logged_fix_sig = sig
            logger.info("[FIX] issue='%s' -> action=%s", safe_issue, safe_action)

    def is_stopped(self) -> bool:
        ext = self._external_is_stopped() if self._external_is_stopped else False
        return ext or self.kill_switch_active or (not self.running)

    # ------------------------------------------------------------------
    # Start / Stop (#botstart / #botstop < 1s halt)
    # ------------------------------------------------------------------
    def start(self, reason: str = "#botstart") -> None:
        self.kill_switch_active = False
        self.paused_stuck = False
        self.panel_alert = ""
        self.running = True
        self._stop_event.clear()
        self._run_loop_sleep_sec = float(self.loop_tick_sec)
        self.last_tick_sleep_sec = float(self.loop_tick_sec)

        now = self._clock()
        self._last_progress_ts = now
        st = self.db.get_character_state()
        self._last_progress_signature = self._progress_signature(st)
        if self._session_start_xp is None and st.get("xp_cur") is not None:
            self._session_start_xp = int(st["xp_cur"])
            self._last_xp_seen = int(st["xp_cur"])

        self.current_task = "starting"
        self.current_reason = f"Started ({reason})"
        self.db.set_kv("kill_switch_active", False)
        self._last_learn_counts = self._snapshot_learn_counts()
        if hasattr(self.gate, "clear_cooldown"):
            self.gate.clear_cooldown("survival:hunger_backoff")
            self.gate.clear_cooldown("survival:thirst_backoff")
        if self.supervisor is not None:
            self.supervisor._last_progress_ts = now
            self.supervisor._last_tick_ts = now
            self.supervisor.mode = "ACTIVE"
            self.supervisor.ladder_level = 0
            self.supervisor.blocked_reason = ""
            self.supervisor._blocked_area = ""
            self.supervisor.reset_recovery()
            try:
                self.supervisor._last_snapshot = self.supervisor._snapshot_metrics(st)
            except Exception:
                self.supervisor._last_snapshot = None

    def stop_with_alert(self, alert_message: str, *, reason: str = "alert_stop") -> None:
        msg = scrub_log_text(str(alert_message or reason))
        self.panel_alert = msg
        try:
            self.db.set_kv("panel_alert", msg)
        except Exception:
            pass
        logger.warning("%s", msg)
        self.stop(reason, kill_switch=True)
        self.current_reason = msg

    def stop(self, reason: str = "#botstop", *, kill_switch: bool = True) -> None:
        self.running = False
        if kill_switch:
            self.kill_switch_active = True
            self.db.set_kv("kill_switch_active", True)
        self._stop_event.set()
        if self._loop_task is not None and not self._loop_task.done():
            self._loop_task.cancel()
        if kill_switch:
            self.current_task = "STOPPED"
            self.current_reason = f"Kill switch engaged ({reason})"
        if self.run_analyzer is not None and self.run_analyzer.active_run_id is not None:
            try:
                self.run_analyzer.finish_run(outcome="stopped" if kill_switch else reason)
                self.run_analyzer.prune_transient_logs()
                if self.self_improver is not None and hasattr(self.self_improver, "review_and_refine"):
                    self.self_improver.review_and_refine()
            except Exception as exc:
                logger.debug("RunAnalyzer stop finalization skipped: %s", exc)
            self._active_run_signature = None
        if self.mastery is not None and hasattr(self.mastery, "write_mastery_report"):
            try:
                self.mastery.write_mastery_report()
            except Exception:
                pass
        logger.info("Orchestrator stopped (%s)", reason)

    async def stop_and_wait(self, reason: str = "#botstop", timeout: float = 0.8) -> None:
        """Halt the loop and await clean stop well within 1 second."""
        self.stop(reason, kill_switch=True)
        if self._loop_task is not None:
            try:
                await asyncio.wait_for(asyncio.shield(self._loop_task), timeout=timeout)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                pass
        await self.push_status_now()

    # ------------------------------------------------------------------
    # Progress & Stuck Detection (5 minutes without XP, room, or level change)
    # ------------------------------------------------------------------
    @staticmethod
    def _progress_signature(state: dict[str, Any]) -> tuple[Any, Any, Any]:
        return (
            state.get("xp_cur"),
            state.get("room_key") or state.get("room_vnum"),
            state.get("level"),
        )

    def record_decision(
        self, task: str, reason: str, blocked_reason: str = ""
    ) -> None:
        self.last_decision = f"{task}: {reason}" if reason else str(task)
        self.decision_history.append(
            {
                "task": str(task),
                "reason": str(reason),
                "blocked_reason": str(blocked_reason or ""),
                "ts": self._clock(),
            }
        )

    def set_bootstrap_step_active(
        self, active: bool, step_name: Optional[str] = None
    ) -> None:
        self._bootstrap_step_active = bool(active)
        self._active_bootstrap_step = step_name if active else None
        if active:
            self._last_progress_ts = self._clock()

    def _update_progress_tracking(self, state: dict[str, Any]) -> bool:
        """Update XP/hr and check 5-minute stuck condition. Returns True if stuck."""
        now = self._clock()
        if self._bootstrap_step_active or (
            self.bootstrap is not None and bool(getattr(self.bootstrap, "step_active", False))
        ):
            self._last_progress_ts = now
            return False

        xp_cur = state.get("xp_cur")
        if xp_cur is not None:
            xp_int = int(xp_cur)
            if self._session_start_xp is None:
                self._session_start_xp = xp_int
            if self._last_xp_seen is not None and xp_int > self._last_xp_seen:
                self._session_xp_accumulated += xp_int - self._last_xp_seen
            self._last_xp_seen = xp_int

        sig = self._progress_signature(state)
        if self._last_progress_signature is None or sig != self._last_progress_signature:
            self._last_progress_signature = sig
            self._last_progress_ts = now
            return False

        if self.running and (now - self._last_progress_ts) >= self.stuck_timeout_sec:
            return True
        return False

    async def _run_no_task_recovery(
        self, *, exclude: tuple[str, ...] = ()
    ) -> str:
        eff_exclude = set(exclude)
        if bool(self.db.get_kv("plain_recall_sets_point_only")):
            eff_exclude.add("recall")
        st_rec = self.db.get_character_state()
        hp_c_r = st_rec.get("hp_cur")
        hp_m_r = st_rec.get("hp_max")
        if (
            hp_m_r is not None
            and int(hp_m_r) > 0
            and hp_c_r is not None
            and int(hp_c_r) < (int(hp_m_r) * 0.5)
        ):
            eff_exclude.add("explore")
            eff_exclude.add("recall")
        base = ("sync_current_room", "explore", "look", "recall")
        available = [a for a in base if a not in eff_exclude] or ["look"]
        act = available[0]
        for _ in range(len(base)):
            cand = base[self._no_task_recovery_idx % len(base)]
            self._no_task_recovery_idx += 1
            if cand not in eff_exclude:
                act = cand
                break
        try:
            if act == "sync_current_room":
                await self.mapper.sync_current_room()
            elif act == "explore":
                await self.mapper.explore(max_steps=1)
            elif act == "look":
                await self.gate.send("look", cooldown_key="orchestrator:no_task_look", respect_cooldown=False)
            elif act == "recall":
                rres = await self.gate.send("recall", cooldown_key="orchestrator:no_task_recall", respect_cooldown=False)
                r_low = "\n".join(str(l) for l in (getattr(rres, "lines", None) or [])).lower()
                if any(
                    p in r_low
                    for p in (
                        "possible recall locations",
                        "recall point set to:",
                        "does not actually recall",
                        "sets your recall point",
                        "choose recall:",
                    )
                ):
                    self.db.set_kv("plain_recall_sets_point_only", True)
        except Exception as exc:
            logger.debug("No-task recovery '%s' failed: %s", act, exc)
        return act

    async def _run_stuck_recovery(self) -> None:
        """Recover from 5-minute stall: look, recall, re-sync map, then pause & report."""
        self.current_task = "stuck_recovery"
        self.current_reason = "No XP, level, or room change for 5 minutes; running recovery."
        self.blocked_reason = self.current_reason
        await self.push_status_now()

        for cmd, cd_key in (
            ("look", "orchestrator:stuck_look"),
            ("recall", "orchestrator:stuck_recall"),
        ):
            if self.is_stopped():
                return
            try:
                await self.gate.send(cmd, cooldown_key=cd_key, respect_cooldown=False)
            except FailedActionError:
                pass

        if not self.is_stopped():
            try:
                await self.mapper.sync_current_room()
            except Exception as exc:
                logger.warning("Map re-sync during stuck recovery failed: %s", exc)

        self.paused_stuck = True
        self.running = False
        self._stop_event.set()
        self.current_task = "PAUSED_STUCK"
        self.current_reason = (
            "Paused after 5-minute stuck recovery (look, recall, map re-sync)."
        )
        self.blocked_reason = self.current_reason
        self.record_decision("PAUSED_STUCK", self.current_reason, self.blocked_reason)
        logger.warning(self.current_reason)
        await self.push_status_now()

    def handle_hallucination_or_idle_text(self, line: str) -> Optional[dict[str, Any]]:
        """Classify idle hallucination vs alignment-out-of-range hallucination."""
        info = LoginManager.classify_idle_or_hallucination(line, self.survival)
        if not info:
            return None
        self.idle_alerts.append(info)
        if info["kind"] == "idle_warning":
            self.idle_warning_pending = True
        elif info["kind"] == "alignment_hallucination":
            logger.warning("Hallucination text occurred while alignment is out of range (%s) — NOT idle warning.", info.get("reason"))
        return info

    async def _run_gear_mob_drop_combat(
        self,
        *,
        mob_name: str,
        item_name: str,
        dest_room: Optional[str],
        player_state: dict[str, Any],
    ) -> dict[str, Any]:
        """Run safety-validated target selection and combat for gear_run mob_drop objectives."""
        from dod_bot_pkg.hunting import clean_mob_name_from_presence, derive_mob_keywords

        cur_rk = str(player_state.get("room_key") or dest_room or "") or None
        clean_mob = clean_mob_name_from_presence(mob_name) or mob_name
        kw_candidates = derive_mob_keywords(clean_mob)
        mob_kw = kw_candidates[0] if kw_candidates else clean_mob.split()[-1].strip(".,!?;:")
        af = getattr(self.combat, "active_fight", None)
        already_fighting = bool(player_state.get("in_combat")) or (af is not None)

        if not already_fighting:
            if self.hunting is not None:
                excl, excl_why = self.hunting.is_excluded_mob(
                    mob_name, player_state, room_key=cur_rk
                )
                if excl:
                    self.blocked_reason = f"hunting_excluded:{excl_why}"
                    return {
                        "gear_run": False,
                        "source_type": "mob_drop",
                        "blocked": True,
                        "outcome": "blocked_by_hunting_safety",
                        "reason": f"hunting_excluded:{excl_why}",
                        "item": item_name,
                        "mob_name": mob_name,
                    }

                bare = mob_name.strip()
                if bare.lower().startswith(("a ", "an ", "the ")):
                    bare = bare.split(None, 1)[1].strip()
                mob_row = self.db.conn.execute(
                    "SELECT consider_text FROM mobs WHERE LOWER(name) IN (LOWER(?), LOWER(?)) LIMIT 1",
                    (mob_name.strip(), bare),
                ).fetchone()
                has_consider = bool(mob_row and mob_row["consider_text"])
                if not has_consider and self.gate is not None:
                    for cand_kw in kw_candidates:
                        cd_key = f"hunting:consider:{cur_rk or 'room'}:{cand_kw}"
                        if self.gate.is_on_cooldown(cd_key):
                            continue
                        try:
                            cres = await self.gate.send(
                                f"consider {cand_kw}",
                                cooldown_key=cd_key,
                                respect_cooldown=False,
                            )
                        except FailedActionError:
                            continue
                        if cres.outcome == "ok" and cres.lines:
                            from dod_bot_pkg.parser import strip_ansi

                            ctext = "\n".join(strip_ansi(l) for l in cres.lines).strip()
                            if not ctext:
                                continue
                            mob_kw = cand_kw
                            parsed_lvl: Optional[int] = None
                            if self.bosses is not None and hasattr(self.bosses, "evaluate_consider"):
                                _, _, _, parsed_lvl = self.bosses.evaluate_consider(ctext)
                            self.db.upsert_mob(
                                name=mob_name.strip(),
                                consider_text=ctext,
                                mob_level=parsed_lvl,
                            )
                            break

                    excl, excl_why = self.hunting.is_excluded_mob(
                        mob_name, player_state, room_key=cur_rk
                    )
                    if excl:
                        self.blocked_reason = f"hunting_excluded:{excl_why}"
                        return {
                            "gear_run": False,
                            "source_type": "mob_drop",
                            "blocked": True,
                            "outcome": "blocked_by_hunting_safety",
                            "reason": f"hunting_excluded:{excl_why}",
                            "item": item_name,
                            "mob_name": mob_name,
                        }

            if self.bosses is not None:
                scout = await self.bosses.scout_mob(
                    mob_kw,
                    mob_name,
                    target_room_key=cur_rk,
                )
                if not scout.get("allow_engage", True):
                    why_b = str(scout.get("block_reason") or "blocked_by_boss_readiness")
                    self.blocked_reason = why_b
                    return {
                        "gear_run": False,
                        "source_type": "mob_drop",
                        "blocked": True,
                        "outcome": "blocked_by_boss_readiness",
                        "reason": why_b,
                        "item": item_name,
                        "mob_name": mob_name,
                    }

            if hasattr(self.combat, "validate_target_safety"):
                safe_ok, safe_why = self.combat.validate_target_safety(
                    mob_kw,
                    mob_name=mob_name,
                    room_key=cur_rk,
                )
                if not safe_ok:
                    why_c = f"combat_unsafe:{safe_why}"
                    self.blocked_reason = why_c
                    return {
                        "gear_run": False,
                        "source_type": "mob_drop",
                        "blocked": True,
                        "outcome": "target_safety_blocked",
                        "reason": why_c,
                        "item": item_name,
                        "mob_name": mob_name,
                    }

        w_type = (
            self.equipment.get_equipped_weapon_type()
            if (self.equipment is not None and hasattr(self.equipment, "get_equipped_weapon_type"))
            else None
        )
        try:
            rot = self.skills.build_combat_rotation(
                target_mob=mob_name,
                in_combat=bool(player_state.get("in_combat")),
                equipped_weapon_type=w_type,
            )
        except TypeError:
            rot = self.skills.build_combat_rotation()
        actions = getattr(rot, "combat_actions", rot)

        if not already_fighting:
            th: dict[str, Any] = {}
            if self.run_analyzer is not None:
                th = self.run_analyzer.get_tactical_thresholds(
                    mob_name=mob_name,
                    area=player_state.get("room_area"),
                )
            if th.get("require_full_hp_before_pull") and self.survival is not None:
                hp_c = int(player_state.get("hp_cur") or 0)
                hp_m = int(player_state.get("hp_max") or 0)
                if hp_m > 0 and hp_c < hp_m and hasattr(self.survival, "cast_best_out_of_combat_heal"):
                    await self.survival.cast_best_out_of_combat_heal(target_hp=hp_m)
            ds = self.db.get_mob_danger_stats(mob_name) if self.bosses is not None else None
            is_boss_target = bool((ds and ds.get("is_boss")) or th.get("pre_buff_required"))
            if self.bosses is not None and is_boss_target:
                await self.bosses.apply_pre_combat_buffs()
            if hasattr(self.combat, "get_verified_combat_styles") and hasattr(
                self.combat, "choose_recommended_combat_style"
            ):
                verified_styles = self.combat.get_verified_combat_styles()
                if verified_styles:
                    rec_style = self.combat.choose_recommended_combat_style(
                        player_state,
                        target_mob=mob_name,
                        is_boss=is_boss_target,
                        tactical_thresholds=th,
                    )
                    if rec_style:
                        await self.combat.set_combat_style(rec_style)

        self.db.set_kv("active_hunt_target", mob_name)
        self.db.set_kv("active_hunt_keyword", mob_kw)
        try:
            c_res = await self.combat.run_combat_step(
                mob_kw,
                actions,
                equipped_weapon_type=w_type,
                mob_name=mob_name,
            )
        except TypeError:
            c_res = await self.combat.run_combat_step(mob_kw, actions)

        if isinstance(c_res, dict) and c_res.get("outcome") in (
            "blocked_by_boss_readiness",
            "guard_hunting_disabled",
            "roaming_aggro_avoided",
            "target_safety_blocked",
        ):
            self.db.set_kv("active_hunt_target", None)
            self.db.set_kv("active_hunt_keyword", None)
            why_blk = str(c_res.get("reason") or c_res.get("outcome"))
            self.blocked_reason = why_blk
            return {
                "gear_run": False,
                "source_type": "mob_drop",
                "blocked": True,
                "outcome": c_res.get("outcome"),
                "reason": why_blk,
                "combat": c_res,
                "item": item_name,
                "mob_name": mob_name,
            }

        if isinstance(c_res, dict) and (
            c_res.get("outcome") == "no_action_available"
            or c_res.get("reason") == "no_action_available"
        ):
            self.db.set_kv("active_hunt_target", None)
            self.db.set_kv("active_hunt_keyword", None)

        # Only a finalized victory for this target establishes that a corpse
        # exists. A mob name alone is not proof that the item is on a corpse;
        # however, after this confirmed kill, the first pickup should try the
        # corpse before falling back to the room floor.
        victory_info = getattr(self.combat, "last_victory_info", None)
        victory_mob = str(victory_info.get("mob_name") or "").strip() if isinstance(victory_info, dict) else ""
        clean_victory_mob = clean_mob_name_from_presence(victory_mob) if victory_mob else ""
        if not clean_victory_mob or clean_victory_mob.lower() != clean_mob.lower():
            loot_res = {
                "picked_up": False,
                "identified": False,
                "reason": "mob_kill_not_confirmed",
            }
        else:
            loot_entries = victory_info.get("loot_items") or []
            target_kw = self.equipment.derive_item_keyword(item_name).lower()
            target_tokens = {
                token for token in re.findall(r"[a-z0-9]+", item_name.lower())
                if token not in {"a", "an", "the", "some", "of", "and"}
            }
            observed_target = None
            for entry in loot_entries:
                if not isinstance(entry, dict):
                    continue
                observed_name = str(entry.get("name") or "").lower()
                observed_tokens = set(re.findall(r"[a-z0-9]+", observed_name))
                if (target_kw and target_kw in observed_tokens) or (
                    target_tokens and target_tokens.issubset(observed_tokens)
                ):
                    observed_target = entry
                    break
            already_in_inventory = bool(observed_target and observed_target.get("in_inventory"))
            loot_res = await self.equipment.pickup_and_identify_loot(
                item_name,
                mob_name=mob_name,
                room_key=dest_room or player_state.get("room_key"),
                already_in_inventory=already_in_inventory,
                from_corpse=not already_in_inventory,
            )
        eq_res = None
        if loot_res.get("picked_up") and loot_res.get("identified"):
            kw = self.equipment.derive_item_keyword(item_name)
            eq_res = await self.equipment.equip_if_upgrade(
                kw,
                loot_res.get("item_key") or item_name,
                verify_score=(player_state.get("hitroll") is not None),
            )
        return {
            "gear_run": True,
            "source_type": "mob_drop",
            "combat": c_res,
            "loot": loot_res,
            "equip": eq_res,
        }

    # ------------------------------------------------------------------
    # Single Step Execution
    # ------------------------------------------------------------------
    def _collect_variety_candidates(
        self, target_mob: str, player_state: dict[str, Any]
    ) -> list[dict[str, Any]]:
        """Collect reachable, alignment-safe, level-appropriate easy mobs for variety cycles."""
        from dod_bot_pkg.combat import CombatEngine
        from dod_bot_pkg.db import normalize_mob_identity
        from dod_bot_pkg.hunting import HuntingManager, clean_mob_name_from_presence, derive_mob_keywords
        from dod_bot_pkg.ladder import KnatSurveyManager
        from dod_bot_pkg.mapper import find_shortest_path

        cur_room = player_state.get("room_key")
        lvl = int(player_state.get("level") or 1)
        ankheg_min = int(getattr(self.hunting, "ankheg_min_level", 25) or 25)
        now_utc = self._now_utc()
        target_low = str(target_mob or "").strip().lower()
        target_norm, _, _ = normalize_mob_identity(target_mob or "")

        room_rows = self.db.conn.execute(
            """
            SELECT room_key, area, dangerous, aggro_on_entry, mobs_seen_json,
                   title, description, danger_reason, aggro_mob_name, vnum
            FROM rooms
            """
        ).fetchall()
        room_map: dict[str, dict[str, Any]] = {str(r["room_key"]): dict(r) for r in room_rows}
        forbidden_rooms: set[str] = set()
        area_safe_cache: dict[str, bool] = {}

        for rk, rdata in room_map.items():
            if int(rdata.get("dangerous") or 0) == 1 or int(rdata.get("aggro_on_entry") or 0) == 1:
                forbidden_rooms.add(rk)
                continue
            if self.db.is_yigos_room(rk) and lvl < ankheg_min:
                east_ex = self.db.get_room_exit(rk, "east")
                if east_ex and east_ex.get("to_room_key"):
                    forbidden_rooms.add(str(east_ex["to_room_key"]))
            if lvl < ankheg_min and HuntingManager.is_keep_eastern_wing_room(rdata):
                forbidden_rooms.add(rk)
                continue
            area = str(rdata.get("area") or "").strip()
            if area and self.area_readiness is not None:
                a_low = area.lower()
                if a_low not in area_safe_cache:
                    try:
                        area_safe_cache[a_low] = bool(
                            self.area_readiness.evaluate_area_for_mapping(area).safe
                        )
                    except Exception:
                        area_safe_cache[a_low] = True
                if not area_safe_cache[a_low]:
                    forbidden_rooms.add(rk)
            if (
                area
                and rk not in forbidden_rooms
                and self.hunting is not None
                and hasattr(self.hunting, "_score_area_level_fit")
            ):
                try:
                    if float(self.hunting._score_area_level_fit(area, lvl)) <= -400.0:
                        forbidden_rooms.add(rk)
                except Exception:
                    pass

        mob_meta: dict[str, dict[str, Any]] = {}
        for mr in self.db.conn.execute(
            "SELECT name, aggro, consider_text, mob_alignment, mob_level FROM mobs"
        ).fetchall():
            md = dict(mr)
            raw_name = str(md.get("name") or "").strip()
            if raw_name:
                mob_meta[raw_name.lower()] = md
                norm_n, _, _ = normalize_mob_identity(raw_name)
                if norm_n:
                    mob_meta.setdefault(norm_n, md)

        danger_meta: dict[str, dict[str, Any]] = {}
        for dr in self.db.conn.execute(
            "SELECT mob_name, is_boss, deaths, danger_score FROM mob_danger_stats"
        ).fetchall():
            dd = dict(dr)
            dm = str(dd.get("mob_name") or "").strip()
            if dm:
                danger_meta[dm.lower()] = dd
                norm_d, _, _ = normalize_mob_identity(dm)
                if norm_d:
                    danger_meta.setdefault(norm_d, dd)

        room_mobs: dict[str, list[str]] = {}
        for rk, rdata in room_map.items():
            if rk in forbidden_rooms:
                continue
            raw_seen = rdata.get("mobs_seen_json")
            if raw_seen:
                try:
                    parsed = json.loads(raw_seen)
                except Exception:
                    parsed = []
                if isinstance(parsed, list):
                    for raw_m in parsed:
                        cname = clean_mob_name_from_presence(str(raw_m))
                        if cname and cname not in room_mobs.get(rk, []):
                            room_mobs.setdefault(rk, []).append(cname)

        for sr in self.db.conn.execute(
            "SELECT mob_name, room_key, state FROM mob_spawns ORDER BY seen_count DESC"
        ).fetchall():
            if str(sr["state"] or "") == "absent_or_killed":
                continue
            rk_s = str(sr["room_key"] or "")
            if not rk_s or rk_s in forbidden_rooms or rk_s not in room_map:
                continue
            cname = clean_mob_name_from_presence(str(sr["mob_name"] or ""))
            if cname and cname not in room_mobs.get(rk_s, []):
                room_mobs.setdefault(rk_s, []).append(cname)

        unsafe_consider_hints = (
            "impossible",
            "far stronger",
            "laugh at your puny",
            "tear you apart",
            "madness",
            "suicidal",
        )
        raw_candidates: list[dict[str, Any]] = []
        for rk, mnames in room_mobs.items():
            path: Optional[list[tuple[str, str]]]
            if cur_room and rk == cur_room:
                path = []
            elif cur_room:
                path = find_shortest_path(
                    self.db,
                    cur_room,
                    rk,
                    avoid_dangerous=True,
                    char_level=lvl,
                    ankheg_min_level=ankheg_min,
                    now_utc=now_utc,
                )
                if path is None or any(step_key in forbidden_rooms for _, step_key in path):
                    continue
            else:
                continue

            area = str(room_map[rk].get("area") or "")
            for mname in mnames:
                mlow = mname.strip().lower()
                if not mlow or mlow == target_low:
                    continue
                if "shopkeep" in mlow or "questmaster" in mlow or "clerk" in mlow:
                    continue
                if KnatSurveyManager.is_guard_mob(mname):
                    if (
                        self.knat_survey is not None
                        and hasattr(self.knat_survey, "can_attack_guard")
                        and not self.knat_survey.can_attack_guard()
                    ):
                        continue
                    elif self.knat_survey is None:
                        continue
                if self.hunting is not None and hasattr(self.hunting, "is_excluded_mob"):
                    excl, _ = self.hunting.is_excluded_mob(mname, player_state, room_key=rk)
                    if excl:
                        continue

                norm_guess, _, _ = normalize_mob_identity(mname)
                if norm_guess and target_norm and norm_guess == target_norm:
                    continue
                md = mob_meta.get(mlow) or (mob_meta.get(norm_guess) if norm_guess else None)
                dd = danger_meta.get(mlow) or (danger_meta.get(norm_guess) if norm_guess else None)

                if md and int(md.get("aggro") or 0) == 1:
                    continue
                mob_align = md.get("mob_alignment") if md else None
                mob_lvl = md.get("mob_level") if md else None
                is_boss = bool(dd and int(dd.get("is_boss") or 0) == 1)
                if dd and int(dd.get("deaths") or 0) > 0:
                    continue
                consider_txt = str((md.get("consider_text") if md else "") or "").lower()
                if is_boss:
                    continue
                if mob_lvl is not None and int(mob_lvl) > lvl + 1:
                    continue
                if consider_txt and any(h in consider_txt for h in unsafe_consider_hints):
                    continue
                if (
                    self.combat is not None
                    and hasattr(self.combat, "is_mob_alignment_safe")
                    and not self.combat.is_mob_alignment_safe(mob_align)
                ):
                    continue

                kws = derive_mob_keywords(mname)
                kw = kws[0] if kws else CombatEngine._keyword_from_mob(mname)
                raw_candidates.append(
                    {
                        "name": mname,
                        "keyword": kw,
                        "mob_alignment": mob_align,
                        "mob_level": int(mob_lvl) if mob_lvl is not None else None,
                        "room_key": rk,
                        "area": area,
                        "path": path,
                        "path_len": len(path),
                    }
                )

        raw_candidates.sort(key=lambda c: (c["path_len"], c["name"].lower()))
        deduped: list[dict[str, Any]] = []
        seen_names: set[str] = set()
        for c in raw_candidates:
            key = c["name"].lower()
            if key in seen_names:
                continue
            seen_names.add(key)
            deduped.append(c)
        return deduped

    async def step_once(self) -> dict[str, Any]:
        """Run one orchestrator cycle: read state -> plan_next_task -> dispatch module."""
        try:
            return await self._step_once_body()
        finally:
            if self._active_obj_cm is not None:
                try:
                    self._active_obj_cm.__exit__(None, None, None)
                except Exception:
                    pass
                self._active_obj_cm = None

    async def _step_once_body(self) -> dict[str, Any]:
        if self.is_stopped():
            return {"executed": False, "reason": "stopped"}

        if self.login is not None and not self.login.is_logged_in:
            if self.login.state.value == "RECONNECTING":
                self.current_task = "login_recovery"
                self.current_reason = "Waiting for reconnect login completion"
                await self.push_status_if_changed()
                ok = await self.login.ensure_logged_in(timeout_sec=10.0)
                return {"executed": ok, "task": "login_recovery"}
            if self.login.state.value == "ERROR_RECONNECT_EXHAUSTED":
                reason = self.login.last_error or "max_reconnect_attempts_exceeded"
                self.watchdog_paused = True
                if self.learning is not None:
                    self.learning.write_watchdog_report(
                        reason,
                        "Watchdog paused bot after repeated failed reconnect attempts.",
                    )
                self.stop(reason, kill_switch=False)
                self.current_task = "WATCHDOG_PAUSED"
                self.current_reason = reason
                await self.push_status_now()
                return {"executed": False, "reason": self.login.state.value}
            if self.login.state.value in ("ERROR_UNKNOWN_SCREEN", "LOGGED_OUT_CLEAN"):
                self.stop(self.login.last_error or self.login.state.value, kill_switch=False)
                return {"executed": False, "reason": self.login.state.value}

        player_state = self.db.get_character_state()
        step_now = self._clock()
        if self._last_step_end_ts is not None:
            gap = step_now - self._last_step_end_ts
            if gap >= 0.5 and not player_state.get("in_combat"):
                self.db.record_perf_metric(
                    "idle_gap",
                    gap,
                    area=player_state.get("room_area"),
                    detail={"task": self.current_task},
                )

        # Idle keepalive (proactive timer or hallucination idle warning when alignment is healthy)
        now = self._clock()
        if not player_state.get("in_combat") and (
            self.idle_warning_pending or (now - self._last_keepalive_ts) >= self.idle_keepalive_sec
        ):
            try:
                await self.gate.send("look", cooldown_key="orchestrator:keepalive", respect_cooldown=False)
                self.idle_warning_pending = False
                self._last_keepalive_ts = now
            except FailedActionError:
                pass

        # Periodic OOC live `affects` reconciliation
        if (
            not player_state.get("in_combat")
            and not self.is_stopped()
            and self.combat is not None
            and hasattr(self.combat, "sync_affects")
            and (now - self._last_affects_sync_ts) >= self.affects_sync_interval_sec
        ):
            self._last_affects_sync_ts = now
            try:
                await self.combat.sync_affects()
            except Exception:
                pass

        # Pre-step OOC hazard & state recovery (sleep hazards, trap/Limbo pockets, lost light)
        if not player_state.get("in_combat") and not self.is_stopped():
            if self.db.get_kv("sleep_hazard_pending_wake"):
                self.db.set_kv("sleep_hazard_pending_wake", False)
                try:
                    pos_pre = str(player_state.get("position") or "").lower()
                    if pos_pre == "sleeping":
                        await self.gate.send("wake", cooldown_key="orchestrator:hazard_wake", respect_cooldown=False)
                    await self.gate.send("stand", cooldown_key="orchestrator:hazard_stand", respect_cooldown=False)
                    self.db.update_character_vitals(position="standing")
                    player_state = self.db.get_character_state()
                except FailedActionError:
                    pass

            cur_rk_pre = player_state.get("room_key")
            cur_rm_pre = self.db.get_room(cur_rk_pre) if cur_rk_pre else None
            if (
                (player_state.get("room_vnum") == 2 or (cur_rm_pre and cur_rm_pre.get("is_trap_pocket")))
                and self.mapper is not None
                and hasattr(self.mapper, "escape_pocket")
                and not self.gate.is_on_cooldown("orchestrator:escape_pocket")
            ):
                try:
                    await self.mapper.escape_pocket()
                    player_state = self.db.get_character_state()
                except Exception:
                    pass

            if (
                (self.db.get_kv("light_needed") or self.db.get_kv("light_out_pending"))
                and self.survival is not None
                and hasattr(self.survival, "ensure_light_equipped")
                and not self.gate.is_on_cooldown("orchestrator:ensure_light")
            ):
                self.db.set_kv("light_out_pending", False)
                try:
                    await self.survival.ensure_light_equipped()
                except Exception:
                    pass

            ms_raw = player_state.get("mental_state")
            if (
                ms_raw is not None
                and abs(int(ms_raw)) >= 20
                and self.survival is not None
                and hasattr(self.survival, "tend_mind")
                and not self.gate.is_on_cooldown("orchestrator:tend_mind")
            ):
                try:
                    tm_res = await self.survival.tend_mind(mapper=self.mapper, max_cycles=1)
                    if tm_res.get("tended"):
                        self.current_task = "tend_mind"
                        self.current_reason = f"Recovering mental state ({tm_res.get('mental_state')})"
                        self._last_keepalive_ts = self._clock()
                        self._last_step_end_ts = self._clock()
                        return {"executed": True, "task": "tend_mind", "reason": self.current_reason, "outcome": tm_res}
                except Exception:
                    pass

        sup_prog: Optional[dict[str, Any]] = None
        if self.supervisor is not None:
            self.supervisor._accumulate_mode_time()
            sup_prog = self.supervisor.update_progress_meter(player_state)

        if self._update_progress_tracking(player_state):
            await self._run_stuck_recovery()
            return {"executed": True, "task": "PAUSED_STUCK", "stuck": True}

        if self.is_stopped():
            return {"executed": False, "reason": "stopped"}

        self._emit_learn_logs()
        self._emit_state_and_needs_log(player_state)

        if self.bootstrap is not None and self.bootstrap.should_run(player_state):
            self.current_task = "bootstrap"
            if self.supervisor is not None:
                self.supervisor.mode = "ACTIVE"
                self.supervisor.activity = "bootstrap"
            self.set_bootstrap_step_active(True, getattr(self.bootstrap, "active_step", "bootstrap"))
            try:
                b_res = await self.bootstrap.run_next_step()
            finally:
                self.set_bootstrap_step_active(False)
            b_reason = str(
                b_res.get("summary")
                or b_res.get("reason")
                or b_res.get("step")
                or "starter bootstrap step"
            )
            self.current_reason = b_reason
            self.blocked_reason = str(b_res.get("blocked_reason") or "")
            self._emit_goal_log("bootstrap", b_reason)
            self.record_decision("bootstrap", b_reason, self.blocked_reason)
            if self.supervisor is not None:
                self.supervisor.record_decision(
                    mode="ACTIVE",
                    activity="bootstrap",
                    reason=b_reason,
                )
            after_b = self.db.get_character_state()
            self._last_progress_signature = self._progress_signature(after_b)
            self._last_progress_ts = self._clock()
            self._last_keepalive_ts = self._clock()
            self._last_step_end_ts = self._clock()
            await self.push_status_if_changed()
            return {"executed": True, "task": "bootstrap", "reason": b_reason, "outcome": b_res}

        # Check 3-minute active-play stall before normal planning
        if (
            self.supervisor is not None
            and self.supervisor.mode != "BLOCKED"
            and sup_prog is not None
            and sup_prog.get("stalled")
            and not player_state.get("in_combat")
        ):
            lad_res = await self.supervisor.run_course_correction_ladder(
                player_state,
                trigger_reason="stalled_3m",
                failed_task=self.current_task,
            )
            self.current_task = f"ladder_L{lad_res['ladder_level']}"
            self.current_reason = f"stall_correction:{lad_res.get('action')}"
            self._emit_goal_log(self.current_task, self.current_reason)
            self._emit_fix_log("stalled_3m", f"ladder_L{lad_res['ladder_level']}:{lad_res.get('action')}")
            self.record_decision(self.current_task, self.current_reason, self.supervisor.blocked_reason)
            await self.push_status_if_changed()
            return {"executed": True, "task": self.current_task, "reason": self.current_reason, "outcome": lad_res}

        # Cartobot probes "list" opportunistically in rooms containing people or mobs.
        # Squishums had a shop-list parser, but no autonomous caller, so shop stock
        # could remain permanently undiscovered and supply/gear planning had no source.
        if not player_state.get("in_combat") and self.catalogue is not None and hasattr(
            self.catalogue, "catalogue_current_room_shop"
        ):
            try:
                shop_scan = await self.catalogue.catalogue_current_room_shop(player_state)
                if shop_scan.get("count"):
                    logger.info(
                        "opportunistic_shop_catalogued room=%s keeper=%s items=%s",
                        player_state.get("room_key"),
                        shop_scan.get("shopkeeper"),
                        shop_scan.get("count"),
                    )
            except Exception:
                logger.exception("opportunistic_shop_catalogue_failed")

        plan = self.planner.plan_next_task(player_state)
        if plan is None or plan.task_type == "idle":
            if self.supervisor is not None and self.supervisor.mode == "BLOCKED":
                cur_area = str(player_state.get("room_area") or "").strip().lower()
                blk_area = str(getattr(self.supervisor, "_blocked_area", "") or "").strip().lower()
                if not (blk_area and cur_area and cur_area != blk_area):
                    self.supervisor.activity = "blocked"
                    self.current_task = "BLOCKED"
                    self.current_reason = self.supervisor.blocked_reason or "BLOCKED: L5 fallback"
                    self.blocked_reason = self.current_reason
                    await self.push_status_if_changed()
                    return {
                        "executed": False,
                        "task": "BLOCKED",
                        "reason": self.supervisor.blocked_reason,
                    }
            why = plan.reason if plan is not None else "planner_returned_none"
            self.blocked_reason = why
            now_warn = self._clock()
            if self._last_no_task_warn_key != f"no_task:{why}" or (now_warn - self._last_no_task_warn_ts) >= 60.0:
                self._last_no_task_warn_key = f"no_task:{why}"
                self._last_no_task_warn_ts = now_warn
                logger.warning("planner_no_task (%s); running recovery step.", why)
            if self.supervisor is not None:
                self.supervisor.ladder_level = (self.supervisor.ladder_level % 5) + 1
                self.supervisor.record_decision(
                    mode=self.supervisor.mode,
                    activity=self.supervisor.activity,
                    ladder_level=self.supervisor.ladder_level,
                    reason=f"planner_no_task:{why}",
                )
                if self.supervisor.ladder_level >= 3:
                    lad_res = await self.supervisor.run_course_correction_ladder(
                        player_state,
                        trigger_reason=f"planner_no_task:{why}",
                    )
                    self.current_task = "recovery"
                    self.current_reason = f"no_task_recovery:L{lad_res['ladder_level']}:{lad_res.get('action')} ({why})"
                    self._emit_goal_log("recovery", self.current_reason)
                    self._emit_fix_log(f"planner_no_task:{why}", f"ladder_L{lad_res['ladder_level']}:{lad_res.get('action')}")
                    self.record_decision("recovery", self.current_reason, self.blocked_reason)
                    self._last_keepalive_ts = self._clock()
                    self._last_step_end_ts = self._clock()
                    await self.push_status_now()
                    return {
                        "executed": True,
                        "task": "recovery",
                        "reason": self.current_reason,
                        "blocked_reason": self.blocked_reason,
                        "outcome": lad_res,
                    }
            rec_action = await self._run_no_task_recovery()
            self.current_task = "recovery"
            self.current_reason = f"no_task_recovery:{rec_action} ({why})"
            self._emit_goal_log("recovery", self.current_reason)
            self._emit_fix_log(f"planner_no_task:{why}", rec_action)
            self.record_decision("recovery", self.current_reason, self.blocked_reason)
            self._last_keepalive_ts = self._clock()
            self._last_step_end_ts = self._clock()
            await self.push_status_now()
            return {
                "executed": True,
                "task": "recovery",
                "reason": self.current_reason,
                "blocked_reason": self.blocked_reason,
                "outcome": {"recovery_action": rec_action},
            }

        # Supervisor recovery coordination (never overrides survival, corpse, bp, or combat)
        if (
            self.supervisor is not None
            and self.supervisor.mode != "BLOCKED"
            and plan.task_type not in (
                "corpse_recovery",
                "roaming_retreat",
                "bp_refill",
                "hunger",
                "thirst",
                "cast_heal",
                "alert_prompt_max_hp",
            )
            and not player_state.get("in_combat")
        ):
            rec_eval = self.supervisor.evaluate_recovery_needed(player_state)
            if plan.task_type == "rest" or rec_eval["needs_recovery"]:
                rec_out = await self.supervisor.run_recovery_cycle(player_state)
                if rec_out.get("mode") == "RECOVERING":
                    self.current_task = "rest"
                    self.current_reason = f"RECOVERING ({', '.join(rec_eval['reasons']) or 'hysteresis'})"
                    self._emit_goal_log("rest", self.current_reason)
                    self.record_decision("rest", self.current_reason)
                    self._last_keepalive_ts = self._clock()
                    self._last_step_end_ts = self._clock()
                    self.supervisor.maybe_write_periodic_report()
                    await self.push_status_if_changed()
                    return {"executed": True, "task": "rest", "reason": self.current_reason, "outcome": rec_out}
            elif self.supervisor.mode == "RECOVERING":
                self.supervisor.reset_recovery()

        meta_top = plan.metadata or {}
        if self.supervisor is not None:
            if self.supervisor.mode == "BLOCKED":
                cur_area = str(player_state.get("room_area") or "").strip().lower()
                blk_area = str(getattr(self.supervisor, "_blocked_area", "") or "").strip().lower()
                area_changed = bool(blk_area and cur_area and cur_area != blk_area)
                act_chk = str(meta_top.get("action") or "").lower()
                target_low = str(plan.target or "").strip().lower()
                has_travel_path = bool(meta_top.get("path"))
                if (
                    not has_travel_path
                    and act_chk in ("relocate_zone", "sweep_low_coverage")
                    and plan.target
                    and player_state.get("room_key")
                    and target_low != blk_area
                    and target_low != cur_area
                ):
                    from dod_bot_pkg.mapper import find_shortest_path

                    char_lvl = (
                        int(player_state["level"])
                        if player_state.get("level") is not None
                        else None
                    )
                    now_utc = self._now_utc()
                    t_rooms = self.db.conn.execute(
                        "SELECT room_key FROM rooms WHERE LOWER(area) = LOWER(?) AND dangerous = 0 ORDER BY vnum ASC",
                        (plan.target,),
                    ).fetchall()
                    for tr in t_rooms:
                        if find_shortest_path(
                            self.db,
                            player_state["room_key"],
                            tr["room_key"],
                            avoid_dangerous=True,
                            char_level=char_lvl,
                            now_utc=now_utc,
                        ):
                            has_travel_path = True
                            break
                strategy_changed = (
                    plan.task_type in ("corpse_recovery", "roaming_retreat", "bp_refill")
                    or (act_chk == "variety_cycle" and bool(target_low))
                    or (
                        act_chk in ("relocate_zone", "sweep_low_coverage")
                        and bool(target_low)
                        and target_low != blk_area
                        and target_low != cur_area
                        and has_travel_path
                    )
                )
                if area_changed or strategy_changed:
                    m_mode, m_act = self.supervisor.map_task_to_activity(plan.task_type, plan.metadata)
                    self.supervisor.mode = m_mode
                    self.supervisor.activity = m_act
                    self.supervisor._blocked_area = ""
                    self.supervisor.blocked_reason = ""
                else:
                    self.supervisor.activity = "blocked"
                    self.current_task = "BLOCKED"
                    self.current_reason = self.supervisor.blocked_reason or "BLOCKED: L5 fallback"
                    self.blocked_reason = self.current_reason
                    await self.push_status_if_changed()
                    return {
                        "executed": False,
                        "task": "BLOCKED",
                        "reason": self.supervisor.blocked_reason,
                    }
            else:
                m_mode, m_act = self.supervisor.map_task_to_activity(plan.task_type, plan.metadata)
                self.supervisor.mode = m_mode
                self.supervisor.activity = m_act

        self.current_task = plan.task_type
        self.current_reason = plan.reason
        self._emit_goal_log(plan.task_type, plan.reason, target=plan.target, metadata=plan.metadata)
        if meta_top.get("data_gate_reason"):
            self.blocked_reason = str(meta_top["data_gate_reason"])
        elif plan.task_type == "travel" and meta_top.get("blocked_boss"):
            self.blocked_reason = "; ".join(str(x) for x in (meta_top.get("reasons") or []))
        elif not (plan.task_type == "travel" and meta_top.get("action", "explore") == "explore"):
            self.blocked_reason = ""
        await self.push_status_if_changed()

        if self.is_stopped():
            return {"executed": False, "reason": "stopped"}

        outcome: Any = None
        t = plan.task_type
        decision_recorded = False
        _pre_step_intel_state = self.live_intel.snapshot_state() if self.live_intel is not None else None
        if self.live_intel is not None:
            if self._active_obj_cm is not None:
                try:
                    self._active_obj_cm.__exit__(None, None, None)
                except Exception:
                    pass
            self._active_obj_cm = self.live_intel.enter_objective(
                objective=self._goal_category_label(t, plan.metadata),
                task_type=str(t),
                reason=str(plan.reason or ""),
                target=(str(plan.target) if plan.target is not None else None),
                metadata=plan.metadata,
            )
            self._active_obj_cm.__enter__()

        if self.run_analyzer is not None and t in (
            "hunting",
            "quest",
            "gear_run",
            "travel",
            "supplies_restock",
            "training",
            "survey",
            "mastery",
        ):
            sig = (
                str(t),
                str(plan.target) if plan.target else None,
                str(player_state.get("room_area")) if player_state.get("room_area") else None,
            )
            if self._active_run_signature != sig or self.run_analyzer.active_run_id is None:
                if self.run_analyzer.active_run_id is not None:
                    self.run_analyzer.finish_run(outcome="completed")
                    self.run_analyzer.prune_transient_logs()
                    if self.self_improver is not None and hasattr(self.self_improver, "review_and_refine"):
                        try:
                            self.self_improver.review_and_refine(current_area=sig[2], target_mob=sig[1])
                        except Exception:
                            pass
                self.run_analyzer.start_run(sig[0], target=sig[1], area=sig[2])
                self._active_run_signature = sig

        if t == "corpse_recovery":
            death_key = plan.target or player_state.get("room_key") or "unknown"
            recall_key = str(self.db.get_kv("recall_room_key") or player_state.get("room_key") or death_key)
            outcome = await self.survival.recover_corpse(death_key, recall_key, mapper=self.mapper)
            if isinstance(outcome, dict) and not outcome.get("recovered"):
                out_code = outcome.get("outcome")
                out_why = outcome.get("reason")
                if out_code == "failed":
                    self.gate.record_failure(
                        "recover_corpse",
                        str(out_why or "corpse_recovery_failed"),
                        cooldown_key="survival:corpse_recovery_backoff",
                    )
                if (
                    (
                        outcome.get("unrecoverable")
                        or out_code in ("unrecoverable", "expired", "failed")
                        or out_why in ("unrecoverable", "expired", "failed")
                    )
                    and self.equipment is not None
                    and hasattr(self.equipment, "plan_lost_corpse_regear")
                ):
                    regear_plan = self.equipment.plan_lost_corpse_regear(player_state)
                    outcome["regear_plan"] = regear_plan
                    try:
                        self.db.set_kv("regear_plan", regear_plan)
                    except Exception:
                        pass

        elif t == "roaming_retreat" and self.ladder is not None:
            outcome = await self.ladder.retreat_from_roaming_aggro(
                mapper=self.mapper,
                combat=self.combat,
            )

        elif t == "bp_refill":
            if self.blood is not None:
                outcome = await self.blood.run_bp_refill_cycle(
                    mapper=self.mapper, combat=self.combat
                )
            else:
                outcome = await self.survival.refill_bp_early(target_mob=plan.target)

        elif t == "hunger":
            outcome = await self.survival.satisfy_hunger()
            if getattr(outcome, "satisfied", False):
                self.combat.hunger_pending = False
                self.gate.clear_cooldown("survival:hunger_backoff")
            else:
                reason_str = getattr(outcome, "reason", None) or "no_food_source"
                cd_sec = self.gate.record_failure(
                    "satisfy_hunger",
                    reason_str,
                    cooldown_key="survival:hunger_backoff",
                )
                logger.warning(
                    "Hunger unsatisfied (%s); backing off hunger checks for %.0fs and continuing.",
                    reason_str,
                    cd_sec,
                )
                outcome = {
                    "satisfied": False,
                    "reason": "no_food_source",
                    "detail": reason_str,
                    "backoff_sec": cd_sec,
                }

        elif t == "thirst":
            outcome = await self.survival.satisfy_thirst()
            if getattr(outcome, "satisfied", False):
                self.combat.thirst_pending = False
                self.gate.clear_cooldown("survival:thirst_backoff")
            else:
                reason_str = getattr(outcome, "reason", None) or "no_water_source"
                cd_sec = self.gate.record_failure(
                    "satisfy_thirst",
                    reason_str,
                    cooldown_key="survival:thirst_backoff",
                )
                logger.warning(
                    "Thirst unsatisfied (%s); backing off thirst checks for %.0fs and continuing.",
                    reason_str,
                    cd_sec,
                )
                outcome = {
                    "satisfied": False,
                    "reason": "no_water_source",
                    "detail": reason_str,
                    "backoff_sec": cd_sec,
                }

        elif t == "cast_heal":
            hp_m = int(player_state.get("hp_max") or 0) or None
            if hasattr(self.survival, "cast_best_out_of_combat_heal"):
                outcome = await self.survival.cast_best_out_of_combat_heal(target_hp=hp_m)
                if not (isinstance(outcome, dict) and outcome.get("healed")):
                    outcome = await self.survival.rest_for_next_fight(
                        target_mob=plan.target,
                        mapper=self.mapper,
                        crawler=self.crawler,
                    )
            else:
                outcome = await self.survival.rest_for_next_fight(
                    target_mob=plan.target,
                    mapper=self.mapper,
                    crawler=self.crawler,
                )

        elif t == "alert_prompt_max_hp" or (
            t == "rest" and (player_state.get("hp_max") is None or int(player_state.get("hp_max") or 0) <= 0)
        ):
            alert_msg = "HP max unknown — configure a prompt showing max HP (e.g. %h/%Hhp)"
            self.stop_with_alert(alert_msg, reason="hp_max_unknown")
            await self.push_status_now()
            return {"executed": False, "task": "STOPPED", "reason": "hp_max_unknown", "alert": alert_msg}

        elif t == "rest":
            outcome = await self.survival.rest_for_next_fight(
                target_mob=plan.target,
                mapper=self.mapper,
                crawler=self.crawler,
            )

        elif t == "training":
            if (plan.metadata or {}).get("action") == "train_stats":
                outcome = await self.skills.train_stats_at_trainer(mapper=self.mapper)
            else:
                outcome = await self.skills.train_unlocked_skills(mapper=self.mapper)

        elif t == "equipment":
            action = (plan.metadata or {}).get("action", "manage_carry")
            if action == "mastery_drain_identify" and self.mastery is not None:
                outcome = await self.mastery.execute_mastery_task(
                    action, plan.metadata or {}, target=plan.target
                )
            elif action == "identify" and plan.target:
                outcome = await self.equipment.identify_item(plan.target)
            elif action == "equip_from_bag":
                outcome = await self.equipment.apply_best_known_loadout()
            elif action == "gear_goal":
                if (
                    hasattr(self.equipment, "has_sufficient_item_data")
                    and not self.equipment.has_sufficient_item_data()
                ):
                    self.blocked_reason = "skipped: no item data"
                    if hasattr(self.equipment, "_record_data_gate_skip"):
                        self.equipment._record_data_gate_skip("gear_goal")
                    self._emit_fix_log("data_gate:no_item_data", "fallback_explore")
                    steps = await self.mapper.explore(max_steps=1)
                    outcome = {"action": "levelling_fallback", "skipped": "no item data", "steps": steps}
                    self.record_decision(t, self.current_reason, self.blocked_reason)
                    decision_recorded = True
                else:
                    want = self.equipment.refresh_want_list()
                    carry = await self.equipment.manage_carry_and_weight(mapper=self.mapper)
                    outcome = {"action": "gear_goal", "want_list": want, "carry": carry}
            else:
                outcome = await self.equipment.manage_carry_and_weight(mapper=self.mapper)
                if (
                    not hasattr(self.equipment, "has_sufficient_item_data")
                    or self.equipment.has_sufficient_item_data()
                ):
                    self.equipment.refresh_want_list()

        elif t == "supplies_restock" and self.supplies is not None:
            outcome = await self.supplies.restock_supplies(mapper=self.mapper)

        elif t == "survey" and self.knat_survey is not None:
            action = (plan.metadata or {}).get("action", "knat_survey")
            if action == "knat_shopping":
                outcome = await self.knat_survey.run_knat_shopping(mapper=self.mapper)
                if hasattr(self.knat_survey, "execute_coin_conversion"):
                    try:
                        from dod_bot_pkg.ladder import plan_coin_conversion

                        cur_st_c = self.db.get_character_state()
                        c_silver = int(cur_st_c.get("silver") or 0) if "silver" in cur_st_c else 0
                        c_copper = int(cur_st_c.get("copper") or 0) if "copper" in cur_st_c else 0
                        c_gold = int(cur_st_c.get("gold") or 0)
                        if plan_coin_conversion(gold=c_gold, silver=c_silver, copper=c_copper).get("needed") and (
                            c_copper >= 100 or c_silver >= 100 or c_gold >= 100
                        ):
                            conv_res = await self.knat_survey.execute_coin_conversion(mapper=self.mapper)
                            if isinstance(outcome, dict):
                                outcome["coin_conversion"] = conv_res
                    except Exception:
                        pass
            elif action == "knat_service":
                svc_role = str((plan.metadata or {}).get("role") or "blacksmith")
                outcome = await self.knat_survey.visit_knat_service(svc_role, mapper=self.mapper)
                if svc_role == "bank" and outcome.get("ok") and hasattr(self.knat_survey, "execute_coin_conversion"):
                    try:
                        from dod_bot_pkg.ladder import plan_coin_conversion

                        cur_st_c = self.db.get_character_state()
                        c_silver = int(cur_st_c.get("silver") or 0) if "silver" in cur_st_c else 0
                        c_copper = int(cur_st_c.get("copper") or 0) if "copper" in cur_st_c else 0
                        c_gold = int(cur_st_c.get("gold") or 0)
                        if plan_coin_conversion(gold=c_gold, silver=c_silver, copper=c_copper).get("needed") and (
                            c_copper >= 100 or c_silver >= 100 or c_gold >= 100
                        ):
                            outcome["coin_conversion"] = await self.knat_survey.execute_coin_conversion(mapper=self.mapper)
                    except Exception:
                        pass
            else:
                outcome = await self.knat_survey.run_street_survey(mapper=self.mapper)

        elif t == "gear_run":
            if (
                hasattr(self.equipment, "has_sufficient_item_data")
                and not self.equipment.has_sufficient_item_data()
            ):
                self.blocked_reason = "skipped: no item data"
                if hasattr(self.equipment, "_record_data_gate_skip"):
                    self.equipment._record_data_gate_skip("gear_run")
                self._emit_fix_log("data_gate:no_item_data", "fallback_explore")
                steps = await self.mapper.explore(max_steps=1)
                outcome = {"gear_run": False, "skipped": "no item data", "reason": "skipped: no item data", "steps": steps}
                self.record_decision(t, self.current_reason, self.blocked_reason)
                decision_recorded = True
            else:
                meta = plan.metadata or {}
                src_type = meta.get("source_type")
                src_name = str(meta.get("source_name") or "")
                item_name = str(plan.target or meta.get("item_name") or "")
                dest_room = meta.get("room_key")
                arrived = True
                if dest_room and player_state.get("room_key") != dest_room:
                    arrived = await self.equipment._travel_to_room(str(dest_room), mapper=self.mapper)

                if not arrived or self.is_stopped():
                    outcome = {"gear_run": False, "reason": "travel_incomplete", "item": item_name}
                elif src_type == "shop" and item_name:
                    kw = self.equipment.derive_item_keyword(item_name)
                    shop_key = str(meta.get("shop_key") or f"{dest_room or 'unknown'}::{src_name or 'shop'}")
                    # A previous ambiguous debit blocks new purchases. Try one
                    # authoritative score refresh before entering the guarded
                    # buy path; if the marker remains, the manager refuses.
                    if self.db.get_kv("wallet_reconciliation_required") and self.supplies is not None:
                        refresh_score = getattr(self.supplies, "ensure_score_stats", None)
                        if callable(refresh_score):
                            await refresh_score(force=True)
                    buy_out = await self.equipment.buy_shop_item_guarded(
                        shop_key,
                        item_name,
                        kw,
                        expected_price=meta.get("price"),
                        currency=str(meta.get("currency") or "gold"),
                        cooldown_key=f"equipment:buy:{kw}",
                    )
                    if buy_out.get("bought"):
                        if buy_out.get("wallet_reconciliation_required") and self.supplies is not None:
                            refresh_score = getattr(self.supplies, "ensure_score_stats", None)
                            if callable(refresh_score):
                                wallet_updates = await refresh_score(force=True)
                                buy_out["wallet_reconciled"] = "total_copper" in wallet_updates
                        inventory_check = await self.equipment.verify_inventory_item(item_name, kw)
                        if not inventory_check.get("verified"):
                            outcome = {
                                "gear_run": False,
                                "reason": "purchase_confirmed_inventory_unverified",
                                "buy": buy_out,
                                "inventory": inventory_check,
                            }
                        else:
                            id_res = await self.equipment.identify_item(kw, item_name_hint=item_name)
                            eq_target = id_res.get("item_key") or item_name
                            eq_res = await self.equipment.equip_if_upgrade(
                                kw,
                                eq_target,
                                verify_score=(player_state.get("hitroll") is not None),
                            )
                            outcome = {
                                "gear_run": True,
                                "source_type": "shop",
                                "buy": buy_out,
                                "inventory": inventory_check,
                                "identify": id_res,
                                "equip": eq_res,
                            }
                    else:
                        outcome = {
                            "gear_run": False,
                            "reason": str(buy_out.get("reason") or "buy_failed"),
                            "item": item_name,
                            "buy": buy_out,
                        }
                elif src_type == "mob_drop" and src_name:
                    outcome = await self._run_gear_mob_drop_combat(
                        mob_name=src_name,
                        item_name=item_name,
                        dest_room=str(dest_room) if dest_room else None,
                        player_state=player_state,
                    )
                elif src_type == "quest" and self.quests is not None:
                    q_target_name = src_name or item_name
                    if (
                        q_target_name
                        and self.db.get_quest(q_target_name) is None
                        and hasattr(self.quests, "plan_catalog_quest")
                    ):
                        cat_e = self.db.get_quest_catalog_entry(q_target_name)
                        if cat_e is not None:
                            self.quests.plan_catalog_quest(cat_e, player_state=player_state)
                    q_res = await self.quests.run_quest_step(
                        target_quest=q_target_name,
                        mapper=self.mapper,
                        combat=self.combat,
                        skills=self.skills,
                        bosses=self.bosses,
                    )
                    outcome = {"gear_run": True, "source_type": "quest", "quest": q_res}
                else:
                    outcome = {"gear_run": False, "reason": "unsupported_gear_source", "item": item_name}

        elif t == "mastery" and self.mastery is not None:
            action = str((plan.metadata or {}).get("action") or "")
            outcome = await self.mastery.execute_mastery_task(
                action, plan.metadata or {}, target=plan.target
            )
            if action == "execute_remort" and isinstance(outcome, dict) and outcome.get("ok"):
                self.blocked_reason = None
                if self.supervisor is not None:
                    self.supervisor.reset_recovery()
                    self.supervisor.record_progress()

        elif t == "quest":
            if self.quests is not None:
                action = (plan.metadata or {}).get("action", "execute_quest")
                if action == "request_clerk":
                    outcome = await self.quests.request_clerk_quest(
                        room_key=(plan.metadata or {}).get("room_key") or plan.target,
                        mapper=self.mapper,
                    )
                elif action == "request_questmaster":
                    outcome = await self.quests.request_questmaster_quest(
                        room_key=(plan.metadata or {}).get("room_key") or plan.target,
                    )
                elif action == "route_quest_hub":
                    path = (plan.metadata or {}).get("path") or []
                    arrived = len(path) == 0
                    for d, nxt in path:
                        if self.is_stopped():
                            break
                        ok_m, _ = await self.mapper.step_move(d, expected_to_key=nxt)
                        if not ok_m:
                            arrived = False
                            break
                        arrived = True
                    if arrived and not self.is_stopped():
                        if (plan.metadata or {}).get("mode") == "questmaster":
                            outcome = await self.quests.request_questmaster_quest(
                                room_key=plan.target,
                            )
                        else:
                            outcome = await self.quests.request_clerk_quest(
                                room_key=plan.target,
                                mapper=self.mapper,
                            )
                    else:
                        outcome = {"accepted": False, "reason": "hub_travel_incomplete"}
                elif action == "unlock_keep_door" and self.mapper is not None and hasattr(self.mapper, "find_and_open_locked_door_with_key"):
                    outcome = await self.mapper.find_and_open_locked_door_with_key(
                        key_name=str((plan.metadata or {}).get("key_name") or "a black key"),
                        area="Hobgoblin Keep",
                    )
                else:
                    outcome = await self.quests.run_quest_step(
                        target_quest=plan.target,
                        mapper=self.mapper,
                        combat=self.combat,
                        skills=self.skills,
                        bosses=self.bosses,
                    )
                    if self.mastery is not None and hasattr(self.mastery, "record_snapshot"):
                        try:
                            self.mastery.record_snapshot()
                        except Exception:
                            pass

        elif t == "hunting":
            action = (plan.metadata or {}).get("action", "combat")
            if action == "variety_cycle" and plan.target:
                candidates = self._collect_variety_candidates(plan.target, player_state)
                meta_v = plan.metadata or {}
                baseline_xp = float(meta_v.get("baseline_xp") or 0.0)
                if baseline_xp <= 0.0:
                    try:
                        enc_list = [
                            r
                            for r in self.db.get_mob_encounters(plan.target, limit=10)
                            if str(r.get("outcome") or "").lower() == "victory"
                            and (r.get("xp_gained") or 0) > 0
                        ]
                        if enc_list:
                            baseline_xp = sum(float(r["xp_gained"]) for r in enc_list) / len(enc_list)
                    except Exception:
                        baseline_xp = 0.0
                if baseline_xp <= 0.0:
                    baseline_xp = 100.0
                trigger_xp = int(meta_v.get("trigger_xp") or 0)
                cur_rk = player_state.get("room_key")
                if (
                    candidates
                    and cur_rk
                    and not any(c.get("room_key") == cur_rk for c in candidates)
                    and candidates[0].get("path")
                    and self.mapper is not None
                    and hasattr(self.mapper, "step_move")
                ):
                    for d, nxt in candidates[0]["path"]:
                        if self.is_stopped():
                            break
                        ok_m, _ = await self.mapper.step_move(d, expected_to_key=nxt)
                        if not ok_m:
                            break
                outcome = await self.combat.run_variety_cycle(
                    target_mob=plan.target,
                    baseline_xp=baseline_xp,
                    trigger_xp=trigger_xp,
                    candidate_easy_mobs=candidates,
                )
                if isinstance(outcome, dict) and (
                    outcome.get("xp_recovered")
                    or not outcome.get("ran")
                    or int(outcome.get("killed") or 0) == 0
                ):
                    self.db.set_kv("variety_cycle_recommended_for", None)
            else:
                from dod_bot_pkg.combat import CombatEngine

                af = getattr(self.combat, "active_fight", None)
                af_kw = str(getattr(af, "target_keyword", "") or "").strip() if af is not None else ""
                if af_kw.lower() == "mob":
                    af_kw = ""
                elif " " in af_kw:
                    af_kw = CombatEngine._keyword_from_mob(af_kw)

                hv_kw = str(self.db.get_kv("active_hunt_keyword") or "").strip()
                if hv_kw.lower() == "mob":
                    hv_kw = ""
                elif " " in hv_kw:
                    hv_kw = CombatEngine._keyword_from_mob(hv_kw)

                raw_target = str(plan.target or "").strip()
                if raw_target.lower() == "mob":
                    raw_target = ""
                elif raw_target and " " in raw_target:
                    hv_full = str(self.db.get_kv("active_hunt_target") or "").strip()
                    if hv_kw and (
                        raw_target.lower() == hv_full.lower()
                        or hv_kw.lower() in raw_target.lower().split()
                    ):
                        raw_target = hv_kw
                    elif raw_target.lower().split()[0] in {"a", "an", "the", "some"}:
                        raw_target = CombatEngine._keyword_from_mob(raw_target)

                target_kw = af_kw or raw_target or hv_kw
                if not target_kw:
                    hv_full = str(self.db.get_kv("active_hunt_target") or "").strip()
                    if hv_full and hv_full.lower() != "mob":
                        target_kw = CombatEngine._keyword_from_mob(hv_full)
                if not target_kw and player_state.get("in_combat") and player_state.get("room_key"):
                    room = self.db.get_room(str(player_state["room_key"]))
                    if room:
                        try:
                            mobs_seen = json.loads(room.get("mobs_seen_json") or "[]")
                        except Exception:
                            mobs_seen = []
                        if isinstance(mobs_seen, list) and mobs_seen:
                            cand_kw = CombatEngine._keyword_from_mob(str(mobs_seen[0]))
                            if cand_kw and cand_kw.lower() != "mob":
                                target_kw = cand_kw

                if action == "pick_and_hunt" and self.hunting is not None:
                    pick = await self.hunting.pick_target(player_state)
                    if pick.get("found"):
                        picked_kw = str(pick.get("keyword") or "").strip()
                        if picked_kw and picked_kw.lower() != "mob":
                            target_kw = CombatEngine._keyword_from_mob(picked_kw) if " " in picked_kw else picked_kw
                    else:
                        outcome = {"hunting": False, "reason": pick.get("reason", "no_target"), "pick": pick}
                        target_kw = ""
                if target_kw:
                    danger_mob = str(
                        (plan.metadata or {}).get("mob_name")
                        or self.db.get_kv("active_hunt_target")
                        or target_kw
                    )
                    w_type = (
                        self.equipment.get_equipped_weapon_type()
                        if (self.equipment is not None and hasattr(self.equipment, "get_equipped_weapon_type"))
                        else None
                    )
                    try:
                        rot = self.skills.build_combat_rotation(
                            target_mob=danger_mob,
                            in_combat=bool(player_state.get("in_combat")),
                            equipped_weapon_type=w_type,
                        )
                    except TypeError:
                        rot = self.skills.build_combat_rotation()
                    actions = getattr(rot, "combat_actions", rot)
                    if not player_state.get("in_combat"):
                        if self.survival is not None and hasattr(self.survival, "check_deity_alignment_guard"):
                            guard = self.survival.check_deity_alignment_guard()
                            if guard.get("block_action"):
                                self.db.set_kv("active_hunt_target", None)
                                self.db.set_kv("active_hunt_keyword", None)
                                outcome = {"hunting": False, "reason": str(guard.get("reason") or "deity_alignment_guard")}
                                target_kw = ""
                        if target_kw:
                            th: dict[str, Any] = {}
                            if self.run_analyzer is not None:
                                th = self.run_analyzer.get_tactical_thresholds(
                                    mob_name=danger_mob,
                                    area=player_state.get("room_area"),
                                )
                            if th.get("require_full_hp_before_pull") and self.survival is not None:
                                hp_c = int(player_state.get("hp_cur") or 0)
                                hp_m = int(player_state.get("hp_max") or 0)
                                if hp_m > 0 and hp_c < hp_m and hasattr(self.survival, "cast_best_out_of_combat_heal"):
                                    await self.survival.cast_best_out_of_combat_heal(target_hp=hp_m)
                            ds = self.db.get_mob_danger_stats(danger_mob) if self.bosses is not None else None
                            is_boss_target = bool((ds and ds.get("is_boss")) or th.get("pre_buff_required"))
                            if self.bosses is not None and is_boss_target:
                                await self.bosses.apply_pre_combat_buffs()
                                if self.skills is not None and hasattr(self.skills, "use_frenzy_warcry"):
                                    await self.skills.use_frenzy_warcry()
                            if hasattr(self.combat, "get_verified_combat_styles") and hasattr(
                                self.combat, "choose_recommended_combat_style"
                            ):
                                verified_styles = self.combat.get_verified_combat_styles()
                                if verified_styles:
                                    rec_style = self.combat.choose_recommended_combat_style(
                                        player_state,
                                        target_mob=danger_mob,
                                        is_boss=is_boss_target,
                                        tactical_thresholds=th,
                                    )
                                    if rec_style:
                                        await self.combat.set_combat_style(rec_style)
                    if target_kw:
                        try:
                            outcome = await self.combat.run_combat_step(
                                target_kw,
                                actions,
                                equipped_weapon_type=w_type,
                            )
                        except TypeError:
                            outcome = await self.combat.run_combat_step(target_kw, actions)
                    if not isinstance(outcome, dict):
                        outcome = {}
                    if isinstance(outcome, dict) and (
                        outcome.get("outcome") in (
                            "no_action_available",
                            "safe_room_blocked",
                            "target_not_here",
                            "target_refused_avoided",
                            "target_safety_blocked",
                            "guard_hunting_disabled",
                        )
                        or outcome.get("reason") == "no_action_available"
                    ):
                        self.db.set_kv("active_hunt_target", None)
                        self.db.set_kv("active_hunt_keyword", None)
                elif not isinstance(outcome, dict) or not outcome:
                    outcome = {"hunting": False, "reason": "no_target_keyword"}

        elif t == "travel":
            meta_tr = plan.metadata or {}
            action = str(meta_tr.get("action", "explore"))
            dest = meta_tr.get("dest") or {}
            allow_cb_flag = bool(meta_tr.get("uses_cartobot") or dest.get("uses_cartobot"))

            def _area_room_keys(area_name: str) -> list[str]:
                rows = self.db.conn.execute(
                    """
                    SELECT room_key, vnum FROM rooms
                    WHERE LOWER(area) = LOWER(?)
                      AND dangerous = 0
                      AND aggro_on_entry = 0
                    ORDER BY vnum ASC
                    """,
                    (area_name,),
                ).fetchall()
                keys = [str(r["room_key"]) for r in rows]
                if allow_cb_flag and hasattr(self.db, "list_cartobot_rooms"):
                    live_by_vnum = {
                        int(r["vnum"]): str(r["room_key"])
                        for r in self.db.conn.execute(
                            "SELECT room_key, vnum FROM rooms WHERE vnum IS NOT NULL"
                        ).fetchall()
                    }
                    for cr in self.db.list_cartobot_rooms(area=area_name):
                        vnum = int(cr["vnum"])
                        key = live_by_vnum.get(vnum) or f"{vnum}::{cr['name']}::{cr['area']}"
                        if key not in keys:
                            keys.append(key)
                return keys
            dest_rk = str(
                dest.get("room_key")
                or (plan.target if action in ("move_to_mob_room", "discover_mob") else "")
                or ""
            )
            target_mob = str(
                meta_tr.get("target_mob")
                or dest.get("target_mob")
                or dest.get("mob_name")
                or ""
            ).strip()
            steps = 0
            move_failed = False

            if action == "traverse_portal" and self.mapper is not None and hasattr(self.mapper, "traverse_portal"):
                port_res = await self.mapper.traverse_portal(
                    meta_tr.get("portal_cmd") or plan.target
                )
                steps = 1 if port_res.get("traversed") else 0
                move_failed = not bool(port_res.get("traversed"))
            elif action == "board_transport" and self.mapper is not None and hasattr(self.mapper, "board_transport"):
                ship_res = await self.mapper.board_transport(meta_tr.get("transport") or plan.target)
                steps = 1 if ship_res.get("boarded") else 0
                move_failed = not bool(ship_res.get("boarded"))
            elif action == "room_trigger" and self.mapper is not None and hasattr(self.mapper, "execute_room_special_trigger"):
                trig_res = await self.mapper.execute_room_special_trigger(
                    room_key=player_state.get("room_key"),
                    trigger_cmd=meta_tr.get("special_trigger") or plan.target,
                )
                steps = 1 if trig_res.get("moved") else 0
                move_failed = not bool(trig_res.get("executed"))
            async def _walk_path_with_recovery(
                initial_path: list[tuple[str, str]],
                goal_rk_opt: Optional[str],
                *,
                goal_area_opt: Optional[str] = None,
            ) -> tuple[int, bool]:
                from dod_bot_pkg.mapper import find_shortest_path

                walked = 0
                excluded_edges: set[tuple[str, str]] = set()
                cur_path = list(initial_path or [])
                reroutes_left = 2
                char_lvl_r = (
                    int(player_state["level"])
                    if player_state.get("level") is not None
                    else None
                )
                while cur_path and not self.is_stopped():
                    failed_edge_dir: Optional[str] = None
                    failed_from_rk: Optional[str] = None
                    for d, nxt in cur_path:
                        if self.is_stopped():
                            break
                        cur_from = str(self.db.get_character_state().get("room_key") or "")
                        ok_m, _ = await self.mapper.step_move(d, expected_to_key=nxt)
                        if ok_m:
                            walked += 1
                        else:
                            failed_edge_dir = str(d).strip().lower()
                            failed_from_rk = cur_from
                            break

                    if failed_edge_dir is None:
                        return walked, False

                    if failed_from_rk:
                        excluded_edges.add((failed_from_rk, failed_edge_dir))
                    if reroutes_left <= 0 or self.is_stopped():
                        return walked, True
                    reroutes_left -= 1

                    # Recompute alternative route from live current room excluding broken edges
                    now_rk = str(self.db.get_character_state().get("room_key") or "")
                    if not now_rk:
                        return walked, True
                    new_path: Optional[list[tuple[str, str]]] = None
                    if goal_rk_opt and now_rk != goal_rk_opt:
                        new_path = find_shortest_path(
                            self.db,
                            now_rk,
                            goal_rk_opt,
                            avoid_dangerous=True,
                            char_level=char_lvl_r,
                            now_utc=self._now_utc(),
                            exclude_edges=excluded_edges,
                            allow_cartobot=allow_cb_flag,
                            include_unverified=allow_cb_flag,
                            repository_death_room_penalty=100,
                        )
                    elif goal_rk_opt and now_rk == goal_rk_opt:
                        return walked, False
                    elif goal_area_opt:
                        for area_room_key in _area_room_keys(goal_area_opt):
                            p_alt = find_shortest_path(
                                self.db,
                                now_rk,
                                area_room_key,
                                avoid_dangerous=True,
                                char_level=char_lvl_r,
                                now_utc=self._now_utc(),
                                exclude_edges=excluded_edges,
                                allow_cartobot=allow_cb_flag,
                                include_unverified=allow_cb_flag,
                                repository_death_room_penalty=100,
                            )
                            if p_alt is not None:
                                new_path = p_alt
                                break
                    if not new_path:
                        return walked, True
                    cur_path = list(new_path)
                return walked, False

            if action == "move_to_mob_room":
                steps, move_failed = await _walk_path_with_recovery(
                    list(dest.get("path") or meta_tr.get("path") or []),
                    dest_rk or None,
                )
                if move_failed and dest_rk and self.hunting is not None and hasattr(self.hunting, "mark_room_unreachable"):
                    self.hunting.mark_room_unreachable(dest_rk)
            elif action == "discover_mob":
                path_d = list(dest.get("path") or meta_tr.get("path") or [])
                steps, move_failed = await _walk_path_with_recovery(
                    path_d,
                    dest_rk or None,
                )
                if move_failed and dest_rk and self.hunting is not None and hasattr(self.hunting, "mark_room_unreachable"):
                    self.hunting.mark_room_unreachable(dest_rk)
                if not move_failed and not self.is_stopped():
                    mid_st = self.db.get_character_state()
                    already_here = False
                    if target_mob and self.hunting is not None:
                        for m_h in self.hunting._mobs_in_current_room(mid_st):
                            if self.hunting._mob_matches_target(m_h, target_mob):
                                already_here = True
                                break
                    if not already_here and (
                        dest.get("discovery_mode") == "frontier" or not path_d
                    ):
                        exp_steps = await self.mapper.explore(max_steps=1)
                        steps += exp_steps
            elif action in ("relocate_zone", "sweep_low_coverage") and plan.target and player_state.get("room_key"):
                pre_path = list(meta_tr.get("path") or [])
                if pre_path:
                    steps, move_failed = await _walk_path_with_recovery(
                        pre_path,
                        dest_rk or None,
                        goal_area_opt=str(plan.target),
                    )
                if steps == 0 and not pre_path and not move_failed:
                    from dod_bot_pkg.mapper import find_shortest_path

                    char_lvl = (
                        int(player_state["level"])
                        if player_state.get("level") is not None
                        else None
                    )
                    now_utc = self._now_utc()
                    target_room_keys = _area_room_keys(str(plan.target))
                    for target_room_key in target_room_keys:
                        p = find_shortest_path(
                            self.db,
                            player_state["room_key"],
                            target_room_key,
                            avoid_dangerous=True,
                            char_level=char_lvl,
                            now_utc=now_utc,
                            allow_cartobot=allow_cb_flag,
                            include_unverified=allow_cb_flag,
                            repository_death_room_penalty=100,
                        )
                        if p:
                            steps, move_failed = await _walk_path_with_recovery(
                                p,
                                target_room_key,
                                goal_area_opt=str(plan.target),
                            )
                            break
                cur_area_tr = str(player_state.get("room_area") or "").strip().lower()
                tgt_area_tr = str(plan.target or "").strip().lower()
                if (
                    steps == 0
                    and not move_failed
                    and not self.is_stopped()
                    and tgt_area_tr
                    and cur_area_tr != tgt_area_tr
                ):
                    try:
                        t_dest_res = await self.mapper.travel_to_destination(
                            destination_area=str(plan.target),
                            ladder=self.ladder,
                            world_intel=self.world_intel,
                        )
                        if isinstance(t_dest_res, dict):
                            t_steps = int(t_dest_res.get("steps") or 0)
                            if t_steps > 0:
                                steps += t_steps
                    except Exception as exc:
                        logger.debug("relocate_zone travel_to_destination fallback failed: %s", exc)
            if (
                steps == 0
                and not move_failed
                and action not in (
                    "move_to_mob_room", "discover_mob", "traverse_portal",
                    "board_transport", "room_trigger", "relocate_zone",
                    "sweep_low_coverage",
                )
                and not self.is_stopped()
            ):
                steps = await self.mapper.explore(max_steps=1)

            after_travel = self.db.get_character_state()
            cur_rk_after = after_travel.get("room_key")
            matched_target_mob: Optional[str] = None
            verified_arrival_checked = False

            if action in ("move_to_mob_room", "discover_mob") and not self.is_stopped():
                path_used = dest.get("path") or meta_tr.get("path") or []
                if not move_failed and (
                    (not path_used and steps == 0)
                    or (dest_rk and cur_rk_after != dest_rk and dest.get("discovery_mode") != "frontier")
                ):
                    await self.mapper.sync_current_room(current_area=after_travel.get("room_area"))
                    after_travel = self.db.get_character_state()
                    cur_rk_after = after_travel.get("room_key")

                if cur_rk_after and target_mob and self.hunting is not None and not move_failed:
                    verified_arrival_checked = True
                    mobs_after = self.hunting._mobs_in_current_room(after_travel)
                    matched_target_mob = next(
                        (m for m in mobs_after if self.hunting._mob_matches_target(m, target_mob)),
                        None,
                    )
                    room_after = self.db.get_room(str(cur_rk_after))
                    no_combat_after = bool(
                        (hasattr(self.db, "is_room_no_combat") and self.db.is_room_no_combat(cur_rk_after))
                        or (room_after and (room_after.get("dangerous") or room_after.get("aggro_on_entry")))
                    )
                    if matched_target_mob and not no_combat_after:
                        excl_m, _ = self.hunting.is_excluded_mob(
                            matched_target_mob, after_travel, room_key=cur_rk_after
                        )
                        if not excl_m:
                            from dod_bot_pkg.hunting import derive_mob_keywords

                            kws_arr = derive_mob_keywords(matched_target_mob)
                            self.db.set_kv("active_hunt_target", matched_target_mob)
                            self.db.set_kv("active_hunt_keyword", kws_arr[0] if kws_arr else matched_target_mob)
                            self.db.record_mob_spawn(
                                matched_target_mob,
                                str(cur_rk_after),
                                after_travel.get("room_vnum"),
                                after_travel.get("room_area"),
                                source="arrival_verify",
                                state="confirmed_present",
                            )
                    elif not matched_target_mob:
                        room_obscured = bool(
                            room_after
                            and (
                                room_after.get("title") == "Unknown Room"
                                or "pitch black" in str(room_after.get("description") or "").lower()
                                or "too dark" in str(room_after.get("description") or "").lower()
                            )
                        )
                        if not room_obscured:
                            if action == "move_to_mob_room" or (dest_rk and cur_rk_after == dest_rk):
                                self.db.record_mob_absent_or_killed(
                                    target_mob,
                                    str(cur_rk_after),
                                    reason="absent",
                                    area=after_travel.get("room_area"),
                                )
                            if hasattr(self.gate, "_cooldowns"):
                                from dod_bot_pkg.db import normalize_mob_identity

                                norm_t, _, _ = normalize_mob_identity(target_mob)
                                self.gate._cooldowns[
                                    f"hunting:discover_checked:{norm_t}:{cur_rk_after}"
                                ] = (1, self._clock() + 45.0)
                        if action == "discover_mob" and hasattr(self.hunting, "query_where_targets"):
                            await self.hunting.query_where_targets(target_mob)

            # Optionally consider & inspect first unseen mob in current arrived room via catalogue
            cur_room = (
                self.db.get_room(cur_rk_after)
                if cur_rk_after
                else None
            )
            if cur_room and cur_room.get("mobs_seen_json"):
                try:
                    mobs = json.loads(cur_room["mobs_seen_json"])
                    if mobs and not self.is_stopped():
                        from dod_bot_pkg.hunting import clean_mob_name_from_presence, derive_mob_keywords

                        mob_name = clean_mob_name_from_presence(str(mobs[0])) or str(mobs[0])
                        kws = derive_mob_keywords(mob_name)
                        kw = kws[0] if kws else mob_name.split()[-1].strip(".,!?;:")
                        await self.catalogue.inspect_mob_consider(kw, mob_name)
                        if hasattr(self.catalogue, "inspect_mob_equipment"):
                            await self.catalogue.inspect_mob_equipment(
                                kw, mob_name, room_key=cur_room.get("room_key")
                            )
                except Exception:
                    pass

            if (
                steps == 0
                and (
                    action in ("explore", "sweep_low_coverage", "relocate_zone")
                    or (action in ("move_to_mob_room", "discover_mob") and (move_failed or not verified_arrival_checked))
                )
                and not self.is_stopped()
                and not meta_top.get("blocked_boss")
            ):
                if action in ("relocate_zone", "sweep_low_coverage") and plan.target and hasattr(self.gate, "_cooldowns"):
                    self.gate._cooldowns[
                        f"planner:unreachable_zone:{str(plan.target).strip().lower()}"
                    ] = (1, self._clock() + 120.0)
                why = f"no_task_or_unexplored_exit_available ({plan.reason})"
                self.blocked_reason = why
                now_warn_e = self._clock()
                if (
                    self._last_no_task_warn_key != f"explore0:{why}"
                    or (now_warn_e - self._last_no_task_warn_ts) >= 60.0
                ):
                    self._last_no_task_warn_key = f"explore0:{why}"
                    self._last_no_task_warn_ts = now_warn_e
                    logger.warning("Exploration yielded 0 steps (%s); running recovery step.", why)
                rec_action = await self._run_no_task_recovery(exclude=("explore",))
                self._emit_fix_log("explore_0_steps", rec_action)
                self.record_decision("recovery", f"no_task_recovery:{rec_action}", self.blocked_reason)
                decision_recorded = True
                outcome = {"steps": 0, "target_area": plan.target, "recovery_action": rec_action}
            else:
                outcome = {
                    "steps": steps,
                    "target_area": plan.target,
                    "arrived_room_key": cur_rk_after,
                    "target_mob": target_mob or None,
                    "target_present": bool(matched_target_mob),
                    "move_failed": move_failed,
                }

        if not decision_recorded:
            self.record_decision(t, plan.reason, self.blocked_reason)

        # Refresh progress signature if state changed during execution
        after_state = self.db.get_character_state()
        self._emit_learn_logs()
        self._emit_state_and_needs_log(after_state)
        if self._progress_signature(after_state) != self._last_progress_signature:
            self._update_progress_tracking(after_state)
        self._last_keepalive_ts = self._clock()
        self._last_step_end_ts = self._clock()

        if self.supervisor is not None:
            after_prog = self.supervisor.update_progress_meter(after_state)
            out_dict = outcome if isinstance(outcome, dict) else {}
            out_str = str(out_dict.get("outcome") or out_dict.get("reason") or "ok")
            failed_flag = (
                out_dict.get("executed") is False
                or out_dict.get("recovered") is False
                or bool(out_dict.get("needs_review"))
                or out_str in (
                    "no_action_available",
                    "blocked",
                    "travel_incomplete",
                    "hub_travel_incomplete",
                    "no_target",
                    "visit_destination_unreachable",
                    "expired",
                    "unrecoverable",
                    "failed",
                )
                or (t == "travel" and out_dict.get("steps") == 0)
                or bool(out_dict.get("skipped"))
            )
            ctx_k = self.supervisor.lessons.build_context_key(
                task_type=t,
                player_state=after_state,
                room_or_step=str(after_state.get("room_key") or ""),
            )
            act_k = f"{t}:{plan.target or (plan.metadata or {}).get('action') or 'step'}"
            self.supervisor.lessons.record_outcome(
                ctx_k,
                act_k,
                out_str,
                success=(False if failed_flag else (bool(after_prog.get("progressed")) or True)),
            )
            if failed_flag and out_dict.get("reason"):
                self.supervisor.lessons.apply_fix(
                    str(out_dict["reason"]),
                    context={"room_key": after_state.get("room_key"), "target": plan.target},
                )
            self.supervisor.record_decision(
                mode=self.supervisor.mode,
                activity=self.supervisor.activity,
                ladder_level=self.supervisor.ladder_level,
                reason=f"{t}:{plan.reason[:80]}",
            )
            self.supervisor.maybe_write_periodic_report()

        if (
            t == "hunting"
            and not after_state.get("in_combat")
            and not self.is_stopped()
            and self.equipment is not None
            and getattr(self.combat, "last_victory_info", None)
        ):
            v_info = self.combat.last_victory_info
            self.combat.last_victory_info = None
            if (
                v_info.get("mob_name")
                and self.hunting is not None
                and hasattr(self.hunting, "record_kill_in_ring")
            ):
                try:
                    self.hunting.record_kill_in_ring(
                        str(v_info["mob_name"]),
                        level=after_state.get("level"),
                        xp_gained=v_info.get("xp_gained"),
                    )
                except Exception:
                    pass
            post_loot_results: list[dict[str, Any]] = []
            if (
                hasattr(self.equipment, "can_carry_more")
                and not self.equipment.can_carry_more()
                and hasattr(self.equipment, "loot_corpse_multipass")
            ):
                try:
                    mp_res = await self.equipment.loot_corpse_multipass(
                        mob_name=v_info.get("mob_name"),
                        room_key=v_info.get("room_key") or after_state.get("room_key"),
                    )
                    if isinstance(outcome, dict):
                        outcome["post_kill_multipass_loot"] = mp_res
                except Exception:
                    pass
            for loot_entry in (v_info.get("loot_items") or []):
                if self.is_stopped():
                    break
                l_name = str(loot_entry.get("name") or "").strip()
                if not l_name:
                    continue
                in_inv = bool(loot_entry.get("in_inventory", False))
                try:
                    id_res = await self.equipment.pickup_and_identify_loot(
                        l_name,
                        mob_name=v_info.get("mob_name"),
                        room_key=v_info.get("room_key") or after_state.get("room_key"),
                        already_in_inventory=in_inv,
                        from_corpse=not in_inv,
                    )
                    eq_res = None
                    if id_res.get("identified") and id_res.get("item_key"):
                        kw = str(id_res.get("keyword") or self.equipment.derive_item_keyword(l_name))
                        eq_res = await self.equipment.equip_if_upgrade(
                            kw,
                            id_res["item_key"],
                            verify_score=(after_state.get("hitroll") is not None),
                        )
                    elif (
                        id_res.get("picked_up")
                        and id_res.get("item_key")
                        and hasattr(self.equipment, "try_equip_seeded_loot")
                    ):
                        kw = str(id_res.get("keyword") or self.equipment.derive_item_keyword(l_name))
                        eq_res = await self.equipment.try_equip_seeded_loot(kw, id_res["item_key"])
                    post_loot_results.append({"item": l_name, "identify": id_res, "equip": eq_res})
                except Exception:
                    continue
            if post_loot_results and isinstance(outcome, dict):
                outcome["post_kill_loot"] = post_loot_results
                hub = getattr(self, "integration", None)
                if hub is not None and hasattr(hub, "emit"):
                    if any(bool((p.get("equip") or {}).get("equipped")) for p in post_loot_results):
                        hub.emit("equipment_changed", {"source": "post_kill_loot", "count": len(post_loot_results)}, source="orchestrator")
                    else:
                        hub.emit("inventory_changed", {"source": "post_kill_loot", "count": len(post_loot_results)}, source="orchestrator")
            if (
                not self.is_stopped()
                and not after_state.get("in_combat")
                and hasattr(self.equipment, "verify_and_sacrifice_corpse")
            ):
                try:
                    sac_res = await self.equipment.verify_and_sacrifice_corpse(
                        mob_name=v_info.get("mob_name"),
                        room_key=v_info.get("room_key") or after_state.get("room_key"),
                    )
                    if isinstance(outcome, dict) and sac_res:
                        outcome["post_kill_sac"] = sac_res
                except Exception:
                    pass

        if (
            t == "hunting"
            and not after_state.get("in_combat")
            and not self.is_stopped()
            and self.hunting is not None
            and hasattr(self.hunting, "pursue_fleeing_target")
            and getattr(self.combat, "last_fled_mob", None)
        ):
            fled_info = self.combat.last_fled_mob
            self.combat.last_fled_mob = None
            if isinstance(fled_info, dict) and fled_info.get("mob_name") and fled_info.get("direction"):
                try:
                    p_res = await self.hunting.pursue_fleeing_target(
                        str(fled_info["mob_name"]),
                        str(fled_info["direction"]),
                        after_state,
                        mapper=self.mapper,
                    )
                    if isinstance(outcome, dict):
                        outcome["pursuit"] = p_res
                except Exception:
                    pass

        if (
            not after_state.get("in_combat")
            and not self.is_stopped()
            and not (self.mastery is not None and self.mastery.is_endgame_mode(after_state))
            and self.equipment is not None
            and hasattr(self.equipment, "is_identify_capable")
            and self.equipment.is_identify_capable()
            and self.db.get_pending_identify_queue(limit=1)
        ):
            try:
                await self.equipment.drain_identify_queue(max_items=5)
            except Exception:
                pass

        crawler_urgent_skip = t in (
            "corpse_recovery",
            "roaming_retreat",
            "bp_refill",
            "cast_heal",
            "recovery",
        )
        crawler_captures_failing = bool(
            self.crawler is not None
            and callable(getattr(self.crawler, "_is_captures_failing", None))
            and self.crawler._is_captures_failing()
        )
        crawler_stopped = bool(
            self.is_stopped()
            or (
                self.crawler is not None
                and hasattr(self.crawler, "is_stopped")
                and self.crawler.is_stopped()
            )
        )
        hp_cur_c = after_state.get("hp_cur")
        hp_max_c = after_state.get("hp_max")
        full_hp_for_crawl = bool(
            hp_cur_c is not None
            and hp_max_c is not None
            and int(hp_max_c) > 0
            and int(hp_cur_c) >= int(hp_max_c)
        )
        k_row_c = self.db.conn.execute("SELECT COUNT(*) AS c FROM kill_history").fetchone()
        kill_cnt_c = int(k_row_c["c"]) if k_row_c else 0
        if (
            kill_cnt_c >= 10
            and full_hp_for_crawl
            and not crawler_urgent_skip
            and not crawler_captures_failing
            and not after_state.get("in_combat")
            and getattr(self.combat, "active_fight", None) is None
            and self.crawler is not None
            and hasattr(self.crawler, "has_pending_background_crawl")
            and self.crawler.has_pending_background_crawl()
            and not crawler_stopped
        ):
            now_crawl = self._clock()
            if t in ("travel", "idle"):
                try:
                    await self.crawler.crawl_remaining_step(max_items=2)
                    self._last_crawl_step_ts = now_crawl
                except Exception:
                    pass
            elif (now_crawl - self._last_crawl_step_ts) >= self.crawl_step_interval_sec:
                try:
                    await self.crawler.crawl_remaining_step(max_items=1)
                    self._last_crawl_step_ts = now_crawl
                except Exception:
                    pass

        if (
            self.equipment is not None
            and hasattr(self.equipment, "reevaluate_loadout_if_needed")
            and bool(self.db.get_kv("loadout_reeval_needed"))
        ):
            try:
                re_res = self.equipment.reevaluate_loadout_if_needed()
                if (
                    not after_state.get("in_combat")
                    and hasattr(self.equipment, "apply_best_known_loadout")
                    and isinstance(re_res, dict)
                    and bool(re_res.get("reevaluated"))
                ):
                    # Recheck ordinary inventory as well as bags: a level-up can make
                    # an already-carried item newly eligible without any bag upgrade.
                    await self.equipment.apply_best_known_loadout()
            except Exception:
                pass

        if self.learning is not None:
            written = self.learning.maybe_write_progress_report(
                task=self.current_task, reason=self.current_reason
            )
            if written is not None:
                if self.catalogue is not None and hasattr(self.catalogue, "write_catalogue_report"):
                    try:
                        self.catalogue.write_catalogue_report()
                    except Exception:
                        pass
                if self.knat_survey is not None and hasattr(self.knat_survey, "write_knat_report"):
                    try:
                        self.knat_survey.write_knat_report()
                    except Exception:
                        pass
                if self.mastery is not None and hasattr(self.mastery, "write_mastery_report"):
                    try:
                        self.mastery.write_mastery_report()
                    except Exception:
                        pass

        if not after_state.get("in_combat") and not self.is_stopped():
            sig_now = self._discovery_signature()
            if self._last_discovery_sig is None or sig_now != self._last_discovery_sig:
                prev_dsig = self._last_discovery_sig
                self._last_discovery_sig = sig_now
                if self.knowledge is not None and hasattr(self.knowledge, "extract_from_all_help_topics"):
                    try:
                        self.knowledge.extract_from_all_help_topics(max_topics=15, incremental=True)
                    except Exception:
                        pass
                if self.world_intel is not None and hasattr(self.world_intel, "index_all_help_topics"):
                    try:
                        self.world_intel.index_all_help_topics(max_topics=15, incremental=True)
                    except Exception:
                        pass
                if prev_dsig is not None:
                    hub = getattr(self, "integration", None)
                    if hub is not None and hasattr(hub, "emit"):
                        hub.emit("discovery_updated", {"signature": sig_now}, source="orchestrator")
                if self.self_improver is not None and hasattr(self.self_improver, "recheck_blocked_goals"):
                    try:
                        self.self_improver.recheck_blocked_goals()
                    except Exception:
                        pass
            if self.self_improver is not None and hasattr(self.self_improver, "review_and_refine"):
                try:
                    row_enc = self.db.conn.execute(
                        "SELECT (SELECT COUNT(*) FROM mob_encounters) + (SELECT COUNT(*) FROM combat_logs) AS cnt"
                    ).fetchone()
                    enc_total = int(row_enc["cnt"]) if row_enc else 0
                    if enc_total > self._last_review_encounter_count:
                        self._last_review_encounter_count = enc_total
                        self.self_improver.review_and_refine(current_area=after_state.get("room_area"))
                except Exception:
                    pass

        if self._active_obj_cm is not None:
            try:
                self._active_obj_cm.__exit__(None, None, None)
            except Exception:
                pass
            self._active_obj_cm = None

        if self.live_intel is not None and _pre_step_intel_state is not None:
            try:
                stall_diag = self.live_intel.record_objective_cycle(
                    task_type=str(t),
                    reason=str(plan.reason or ""),
                    target=(str(plan.target) if plan.target is not None else None),
                    pre_state=_pre_step_intel_state,
                    post_state=self.live_intel.snapshot_state(),
                )
                hp_cur_s = after_state.get("hp_cur")
                hp_max_s = after_state.get("hp_max")
                low_hp_stall_guard = bool(
                    hp_max_s is not None
                    and int(hp_max_s) > 0
                    and hp_cur_s is not None
                    and int(hp_cur_s) < (int(hp_max_s) * 0.5)
                )
                if (
                    stall_diag is not None
                    and stall_diag.get("category") == "stalled_objective"
                    and str(t) not in ("rest", "cast_heal", "recovery")
                    and not low_hp_stall_guard
                    and not after_state.get("in_combat")
                    and not self.is_stopped()
                ):
                    alt = await self._run_no_task_recovery(exclude=(str(t),))
                    self._emit_fix_log(f"stalled_objective:{t}", f"alt_recovery:{alt}")
            except Exception:
                pass

        hub = getattr(self, "integration", None)
        if hub is not None and hasattr(hub, "emit"):
            out_dict_ev = outcome if isinstance(outcome, dict) else {}
            out_str_ev = str(out_dict_ev.get("outcome") or out_dict_ev.get("reason") or "ok")
            step_failed_ev = (
                out_dict_ev.get("executed") is False
                or out_dict_ev.get("recovered") is False
                or bool(out_dict_ev.get("needs_review"))
                or out_str_ev in (
                    "no_action_available",
                    "blocked",
                    "travel_incomplete",
                    "hub_travel_incomplete",
                    "no_target",
                    "visit_destination_unreachable",
                    "expired",
                    "unrecoverable",
                    "failed",
                )
                or bool(out_dict_ev.get("move_failed"))
            )
            if step_failed_ev:
                hub.emit(
                    "action_failed",
                    {
                        "task_key": f"{t}:{plan.target or (plan.metadata or {}).get('action') or 'step'}",
                        "task_type": t,
                        "reason": out_str_ev,
                        "target": plan.target,
                    },
                    source="orchestrator",
                )
            hub.emit(
                "task_completed",
                {
                    "task": t,
                    "reason": plan.reason,
                    "target": plan.target,
                    "area": after_state.get("room_area"),
                    "outcome_status": "failed" if step_failed_ev else "ok",
                },
                source="orchestrator",
            )

        step_executed = not bool(isinstance(outcome, dict) and outcome.get("executed") is False)
        return {"executed": step_executed, "task": t, "reason": plan.reason, "outcome": outcome}

    # ------------------------------------------------------------------
    # Background Loops & Display-Only Status Payload
    # ------------------------------------------------------------------
    async def run_loop(self) -> None:
        try:
            while self.running and not self.is_stopped():
                tx_before = int(getattr(self.gate, "transmit_count", 0))
                cmd_row_before = self.db.conn.execute(
                    "SELECT COALESCE(MAX(id), 0) AS m FROM command_log"
                ).fetchone()
                cmd_before = int(cmd_row_before["m"]) if cmd_row_before else 0

                step_res = await self.step_once()
                if self.is_stopped():
                    break

                tx_after = int(getattr(self.gate, "transmit_count", 0))
                cmd_row_after = self.db.conn.execute(
                    "SELECT COALESCE(MAX(id), 0) AS m FROM command_log"
                ).fetchone()
                cmd_after = int(cmd_row_after["m"]) if cmd_row_after else 0

                sent_any = (tx_after > tx_before) or (cmd_after > cmd_before)
                after_st = self.db.get_character_state()
                in_combat_now = bool(after_st.get("in_combat")) or (
                    getattr(self.combat, "active_fight", None) is not None
                )

                if sent_any or in_combat_now:
                    tick_sleep = self.loop_tick_sec
                else:
                    prev_sleep = float(self._run_loop_sleep_sec or self.loop_tick_sec or 0.05)
                    if prev_sleep < 1.0:
                        tick_sleep = min(5.0, max(1.0, self.loop_tick_sec))
                    else:
                        tick_sleep = min(5.0, prev_sleep * 2.0)

                self._run_loop_sleep_sec = tick_sleep
                self.last_tick_sleep_sec = tick_sleep

                try:
                    await asyncio.wait_for(self._stop_event.wait(), timeout=tick_sleep)
                    break
                except asyncio.TimeoutError:
                    continue
        except asyncio.CancelledError:
            pass

    def start_background_tasks(self) -> None:
        if self._loop_task is None or self._loop_task.done():
            self._loop_task = asyncio.create_task(self.run_loop())
        if self._status_task is None or self._status_task.done():
            self._status_task = asyncio.create_task(self._status_broadcast_loop())

    async def _status_broadcast_loop(self) -> None:
        try:
            while True:
                await self.push_status_now()
                await asyncio.sleep(self.status_interval_sec)
        except asyncio.CancelledError:
            pass

    def build_status_payload(self) -> dict[str, Any]:
        st = self.db.get_character_state()
        area_name = st.get("room_area") or "Unknown"
        area_row = self.db.get_area(area_name) if area_name != "Unknown" else None
        rec_range = (
            area_row.get("level_range")
            if area_row and area_row.get("level_range")
            else (
                f"{area_row['rec_min_level']}-{area_row['rec_max_level']}"
                if area_row and area_row.get("rec_min_level") is not None and area_row.get("rec_max_level") is not None
                else "Unknown"
            )
        )

        # XP per hour from combat_logs + xp delta over session elapsed hours
        elapsed_hours = max(1.0 / 3600.0, (self._clock() - self._session_start_ts) / 3600.0)
        combat_xp_row = self.db.conn.execute(
            "SELECT COALESCE(SUM(xp_gained), 0) AS total_xp FROM combat_logs WHERE result = 'victory'"
        ).fetchone()
        logged_xp = int(combat_xp_row["total_xp"]) if combat_xp_row else 0
        total_xp = max(self._session_xp_accumulated, logged_xp)
        xp_per_hour = round(total_xp / elapsed_hours, 1)

        death_row = self.db.conn.execute(
            "SELECT COUNT(*) AS c FROM combat_logs WHERE result = 'death'"
        ).fetchone()
        deaths = int(death_row["c"]) if death_row else 0

        last_cmd_row = self.db.conn.execute(
            "SELECT command FROM command_log ORDER BY id DESC LIMIT 1"
        ).fetchone()
        last_command = str(last_cmd_row["command"]) if last_cmd_row else "none"

        unknown_count = self.db.get_unknown_lines_distinct_count(unresolved_only=True)

        ks_active = bool(self.kill_switch_active or (self._external_is_stopped() if self._external_is_stopped else False))
        state_str = (
            "PAUSED_STUCK"
            if self.paused_stuck
            else ("RUNNING" if (self.running and not ks_active) else "STOPPED")
        )
        diag = self._diagnostics_provider() if self._diagnostics_provider else {}
        alert_text = str(diag.get("alert") or self.panel_alert or "")
        banner_text = (
            alert_text
            if alert_text
            else ("PAUSED (STUCK)" if self.paused_stuck else ("KILL SWITCH ENGAGED" if ks_active else ""))
        )

        sup_fields = (
            self.supervisor.status_fields()
            if self.supervisor is not None
            else {
                "mode": "ACTIVE" if state_str == "RUNNING" else state_str,
                "activity": self.current_task,
                "time_since_last_progress": round(max(0.0, self._clock() - self._last_progress_ts), 1),
                "ladder_level": 0,
                "last_lesson": "none",
                "last_fix": "none",
                "stalled": False,
            }
        )

        now_utc = self.db._now_utc() if hasattr(self.db, "_now_utc") else time.time()
        try:
            q_row = self.db.conn.execute(
                "SELECT COUNT(*) AS c FROM rooms WHERE quarantined_until_utc IS NOT NULL AND quarantined_until_utc > ?",
                (now_utc,),
            ).fetchone()
            quarantined_rooms_count = int(q_row["c"]) if q_row else 0
        except Exception:
            quarantined_rooms_count = 0
        try:
            w_row = self.db.conn.execute(
                "SELECT COUNT(*) AS c FROM areas WHERE worn_out_until_utc IS NOT NULL AND worn_out_until_utc > ?",
                (now_utc,),
            ).fetchone()
            worn_out_areas_count = int(w_row["c"]) if w_row else 0
        except Exception:
            worn_out_areas_count = 0
        try:
            recent_lessons = [
                {
                    "lesson_key": r.get("lesson_key"),
                    "domain": r.get("domain"),
                    "scope": r.get("scope"),
                }
                for r in (self.db.get_process_lessons(limit=5) or [])
            ]
        except Exception:
            recent_lessons = []
        bank_kv = self.db.get_kv("bank_balance") or {}
        bank_balance_copper = int(bank_kv.get("total_copper") or 0) if isinstance(bank_kv, dict) else 0

        return {
            "type": "status",
            "action": "status",
            "state": state_str,
            "mode": sup_fields["mode"],
            "activity": sup_fields["activity"],
            "time_since_last_progress": sup_fields["time_since_last_progress"],
            "ladder_level": sup_fields["ladder_level"],
            "needs_summary": sup_fields.get("needs_summary") or self.latest_needs_summary,
            "last_lesson": sup_fields["last_lesson"],
            "last_fix": sup_fields["last_fix"],
            "think_summary": self.latest_think_summary,
            "stalled": sup_fields["stalled"],
            "kill_switch": ks_active,
            "banner": banner_text,
            "alert": alert_text,
            "task": self.current_task,
            "reason": self.current_reason,
            "last_decision": self.last_decision,
            "blocked_reason": self.blocked_reason,
            "recent_decisions": list(self.decision_history),
            "transport_mode": str(diag.get("transport_mode") or "none"),
            "hp_cur": st.get("hp_cur"),
            "hp_max": st.get("hp_max"),
            "resource_cur": st.get("resource_cur"),
            "resource_max": st.get("resource_max"),
            "resource_type": st.get("resource_type") or "mana",
            "mv_cur": st.get("mv_cur"),
            "mv_max": st.get("mv_max"),
            "area": area_name,
            "rec_level_range": rec_range,
            "xp_per_hour": xp_per_hour,
            "deaths": deaths,
            "last_command": last_command,
            "unknown_lines_count": unknown_count,
            "last_recognised_prompt": str(diag.get("last_recognised_prompt") or st.get("last_prompt") or "none"),
            "capture_timeout_count": int(diag.get("capture_timeout_count") or 0),
            "consecutive_capture_timeouts": int(diag.get("consecutive_capture_timeouts") or 0),
            "quarantined_rooms_count": quarantined_rooms_count,
            "worn_out_areas_count": worn_out_areas_count,
            "light_needed": bool(self.db.get_kv("light_needed", False)),
            "bank_balance_copper": bank_balance_copper,
            "recent_process_lessons": recent_lessons,
            "world_intelligence": self.world_intel.get_summary() if self.world_intel is not None else {},
        }

    async def push_status_now(self) -> dict[str, Any]:
        payload = self.build_status_payload()
        self._last_status_task_emitted = payload["task"]
        if self._emit_status is not None:
            try:
                await self._emit_status(payload)
            except Exception as exc:
                logger.debug("Status emit skipped: %s", exc)
        return payload

    async def push_status_if_changed(self) -> Optional[dict[str, Any]]:
        if self.current_task != self._last_status_task_emitted:
            return await self.push_status_now()
        return None
