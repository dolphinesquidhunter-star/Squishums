"""Run logging, death-cause analysis, tactical auto-tuning & bounded log pruning (Python 3.10+ stdlib only)."""

from __future__ import annotations

import json
import re
import time
from datetime import datetime
from typing import Any, Callable, Optional

from dod_bot_pkg.db import BotDatabase, utc_now_iso

DEFAULT_RETENTION_CAPS: dict[str, int] = {
    "raw_logs": 15000,
    "command_log": 5000,
    "combat_events": 5000,
    "perf_metrics": 5000,
    "combat_logs": 2000,
    "learning_snapshots": 500,
}

# Permanent reference knowledge & analytical state — NEVER pruned by log retention
PERMANENT_TABLES: frozenset[str] = frozenset(
    {
        "help_topics",
        "skills",
        "command_registry",
        "areas",
        "rooms",
        "room_exits",
        "items",
        "item_stats",
        "item_restrictions",
        "mobs",
        "quests",
        "quest_catalog",
        "riddle_bank",
        "alignment_rules",
        "runs",
        "death_analyses",
        "tactical_overrides",
        "analyzed_texts",
        "adaptive_params",
        "strategy_experiments",
        "process_lessons",
        "character_skills",
        "mob_immunities",
        "mastery_snapshots",
        "mob_encounters",
        "combat_rounds",
        "combat_round_events",
        "knowledge_claims",
        "knowledge_claim_evidence",
        "knowledge_unparsed_segments",
        "discovered_portals",
        "discovered_transports",
        "room_special_triggers",
        "gear_swap_history",
        "damage_verb_observations",
        "damage_verb_stats",
        "help_claims",
        "mechanic_hypotheses",
        "experiment_protocols",
        "experiment_trials",
        "discovery_facts",
        "contradictions",
    }
)

_TRANSIENT_LOG_TABLES: tuple[str, ...] = (
    "raw_logs",
    "command_log",
    "combat_events",
    "perf_metrics",
    "combat_logs",
    "learning_snapshots",
)

_BP_DEATH_RE = re.compile(
    r"(?:starved?\s+for\s+blood|out\s+of\s+blood|lack\s+of\s+blood|blood\s+points?\s+reach(?:ed)?\s+0|bp\s+reached\s+0)",
    re.IGNORECASE,
)
_ZAP_DEATH_RE = re.compile(
    r"(?:you\s+are\s+zapped|zapped\s+by|wrong\s+alignment|too\s+evil|too\s+good|for\s+evil\s+people|for\s+good\s+people)",
    re.IGNORECASE,
)
_FLEE_FAIL_RE = re.compile(
    r"(?:you\s+failed\s+to\s+flee|couldn't\s+escape|cannot\s+flee|no\s+way\s+out|blocked\s+your\s+escape|panicked\s+but\s+couldn't|flee.*failed)",
    re.IGNORECASE,
)
_DOT_STATUS_RE = re.compile(
    r"(?:you\s+(?:are|feel)\s+(?:very\s+)?poison(?:ed)?|shiver(?:s)?\s+(?:and\s+suffer\s+)?(?:from\s+)?poison|you\s+shiver\s+and\s+suffer|you\s+burn\s+from|bleeding\s+wounds|wither(?:ing)?|plague|disease)",
    re.IGNORECASE,
)


class RunAnalyzer:
    """Tracks run efficiency, diagnoses deaths into tactical overrides, and bounds transient logs."""

    def __init__(
        self,
        db: BotDatabase,
        *,
        clock: Optional[Callable[[], float]] = None,
        retention_caps: Optional[dict[str, int]] = None,
        knowledge: Optional[Any] = None,
        world_intel: Optional[Any] = None,
    ) -> None:
        self.db = db
        self._clock = clock or time.monotonic
        self.knowledge = knowledge
        self.world_intel = world_intel
        self.retention_caps: dict[str, int] = dict(DEFAULT_RETENTION_CAPS)
        if retention_caps:
            for k, v in retention_caps.items():
                if k in _TRANSIENT_LOG_TABLES:
                    self.retention_caps[k] = int(v)

        self.active_run_id: Optional[int] = None
        self._heals_cast: int = 0
        self._consumables_used: int = 0
        self._timeouts: int = 0

    def _max_table_id(self, table_name: str) -> int:
        row = self.db.conn.execute(f"SELECT COALESCE(MAX(id), 0) AS m FROM {table_name}").fetchone()
        return int(row["m"]) if row else 0

    def record_heal_cast(self, count: int = 1) -> None:
        self._heals_cast += max(0, int(count))

    def record_consumable_used(self, count: int = 1) -> None:
        self._consumables_used += max(0, int(count))

    def record_timeout(self, count: int = 1) -> None:
        self._timeouts += max(0, int(count))

    # ------------------------------------------------------------------
    # 1. Run Lifecycle & Metrics
    # ------------------------------------------------------------------
    def start_run(
        self,
        run_type: str,
        *,
        target: Optional[str] = None,
        area: Optional[str] = None,
    ) -> int:
        if self.active_run_id is not None:
            self.finish_run(outcome="superseded")

        st = self.db.get_character_state()
        eff_area = area if area is not None else st.get("room_area")
        start_raw_id = self._max_table_id("raw_logs")
        start_cmd_id = self._max_table_id("command_log")
        start_combat_id = self._max_table_id("combat_logs")
        start_encounter_id = self._max_table_id("mob_encounters")
        start_combat_event_id = self._max_table_id("combat_events")
        baseline = {
            "start_clock": float(self._clock()),
            "start_copper": int(st.get("total_copper") or 0),
            "start_gold": int(st.get("gold") or 0),
            "start_raw_id": start_raw_id,
            "start_cmd_id": start_cmd_id,
            "start_combat_id": start_combat_id,
            "start_encounter_id": start_encounter_id,
            "start_combat_event_id": start_combat_event_id,
            "heals_cast_base": self._heals_cast,
            "consumables_used_base": self._consumables_used,
            "timeouts_base": self._timeouts,
        }
        run_id = self.db.insert_run(
            run_type=run_type.strip().lower(),
            target=target,
            area=eff_area,
            char_name=st.get("char_name"),
            class_name=st.get("class_name"),
            start_level=st.get("level"),
            start_xp=st.get("xp_cur"),
            raw_log_start_id=start_raw_id,
            summary_json=baseline,
            started_at=utc_now_iso(),
        )
        self.active_run_id = run_id
        return run_id

    def finish_run(
        self,
        outcome: str = "completed",
        *,
        run_id: Optional[int] = None,
    ) -> Optional[dict[str, Any]]:
        target_id = run_id if run_id is not None else self.active_run_id
        if target_id is None:
            active = self.db.get_active_runs()
            if not active:
                return None
            target_id = int(active[-1]["id"])

        row = self.db.get_run(target_id)
        if row is None:
            if self.active_run_id == target_id:
                self.active_run_id = None
            return None

        current_state = self.db.get_character_state()
        run_char = str(row.get("char_name") or "").strip().lower()
        run_class = str(row.get("class_name") or "").strip().lower()
        current_char = str(current_state.get("char_name") or "").strip().lower()
        current_class = str(current_state.get("class_name") or "").strip().lower()
        if not run_char or not run_class or run_char != current_char or run_class != current_class:
            try:
                mismatch_summary = json.loads(row.get("summary_json") or "{}")
                if not isinstance(mismatch_summary, dict):
                    mismatch_summary = {}
            except Exception:
                mismatch_summary = {}
            mismatch_summary["identity_mismatch"] = {
                "run_character": run_char or None,
                "run_class": run_class or None,
                "current_character": current_char or None,
                "current_class": current_class or None,
            }
            now_iso = utc_now_iso()
            self.db.update_run(
                target_id,
                raw_log_end_id=self._max_table_id("raw_logs"),
                outcome="identity_changed",
                analyzed=1,
                summary_json=mismatch_summary,
                ended_at=now_iso,
            )
            if self.active_run_id == target_id:
                self.active_run_id = None
            return self.db.get_run(target_id)

        try:
            baseline = json.loads(row.get("summary_json") or "{}")
            if not isinstance(baseline, dict):
                baseline = {}
        except Exception:
            baseline = {}

        now_clock = float(self._clock())
        start_clock = float(baseline.get("start_clock", now_clock))
        duration_sec = max(0.0, now_clock - start_clock)
        now_iso = utc_now_iso()
        if duration_sec <= 0.0 and row.get("started_at"):
            try:
                t0 = datetime.fromisoformat(str(row["started_at"]))
                t1 = datetime.fromisoformat(now_iso)
                duration_sec = max(0.0, (t1 - t0).total_seconds())
            except Exception:
                duration_sec = 0.0

        st = self.db.get_character_state()
        start_combat_id = int(baseline.get("start_combat_id") or 0)
        start_encounter_id = int(baseline.get("start_encounter_id") or 0)
        start_cmd_id = int(baseline.get("start_cmd_id") or 0)

        encounter_columns = {
            row["name"] for row in self.db.conn.execute("PRAGMA table_info(mob_encounters)").fetchall()
        }
        if {"char_key", "class_key"}.issubset(encounter_columns):
            enc_rows = [
                dict(r)
                for r in self.db.conn.execute(
                    """
                    SELECT outcome, xp_gained, measurement_confidence, clean_rounds_count, confounded_rounds_count
                    FROM mob_encounters
                    WHERE id > ? AND char_key = ? AND class_key = ?
                    """,
                    (start_encounter_id, run_char, run_class),
                ).fetchall()
            ]
        else:
            enc_rows = []
        clean_encounters = 0
        confounded_encounters = 0
        telemetry_source = "phase2c"
        if enc_rows:
            kills = sum(1 for r in enc_rows if str(r.get("outcome") or "").lower() == "victory")
            deaths = sum(1 for r in enc_rows if str(r.get("outcome") or "").lower() == "death")
            flees = sum(
                1 for r in enc_rows if str(r.get("outcome") or "").lower() in ("flee", "fled", "recalled")
            )
            combat_xp = sum(
                int(r.get("xp_gained") or 0)
                for r in enc_rows
                if str(r.get("outcome") or "").lower() == "victory"
            )
            for r in enc_rows:
                mc = str(r.get("measurement_confidence") or "").strip().lower()
                if mc in ("clean", "partial"):
                    clean_encounters += 1
                elif mc in ("confounded", "unmeasured") or int(r.get("confounded_rounds_count") or 0) > 0:
                    confounded_encounters += 1
        else:
            telemetry_source = "legacy_combat_logs"
            combat_columns = {
                row["name"] for row in self.db.conn.execute("PRAGMA table_info(combat_logs)").fetchall()
            }
            if {"char_key", "class_key"}.issubset(combat_columns):
                combat_rows = self.db.conn.execute(
                    """
                    SELECT result, xp_gained FROM combat_logs
                    WHERE id > ? AND char_key = ? AND class_key = ?
                    """,
                    (start_combat_id, run_char, run_class),
                ).fetchall()
            else:
                combat_rows = []
            kills = sum(1 for r in combat_rows if r["result"] == "victory")
            deaths = sum(1 for r in combat_rows if r["result"] == "death")
            flees = sum(1 for r in combat_rows if r["result"] in ("fled", "recalled"))
            combat_xp = sum(int(r["xp_gained"] or 0) for r in combat_rows if r["result"] == "victory")

        start_xp = row.get("start_xp")
        end_xp = st.get("xp_cur")
        start_lvl = row.get("start_level")
        end_lvl = st.get("level")
        state_xp_delta = 0
        if start_xp is not None and end_xp is not None:
            if (end_lvl is None or start_lvl is None or int(end_lvl) == int(start_lvl)) and int(end_xp) >= int(start_xp):
                state_xp_delta = int(end_xp) - int(start_xp)
        xp_gained = max(combat_xp, state_xp_delta, 0)

        start_copper = int(baseline.get("start_copper") or 0)
        end_copper = int(st.get("total_copper") or 0)
        copper_delta = max(0, end_copper - start_copper)

        start_gold = int(baseline.get("start_gold") or 0)
        end_gold = int(st.get("gold") or 0)
        gold_delta = max(0, end_gold - start_gold)

        if copper_delta == 0 and gold_delta > 0:
            copper_gained = gold_delta * 100
            gold_gained = gold_delta
        elif gold_delta == 0 and copper_delta >= 100:
            copper_gained = copper_delta
            gold_gained = copper_delta // 100
        else:
            copper_gained = copper_delta
            gold_gained = gold_delta

        cmd_row = self.db.conn.execute(
            """
            SELECT
                COUNT(*) AS total,
                COALESCE(SUM(CASE WHEN outcome != 'ok' THEN 1 ELSE 0 END), 0) AS fails
            FROM command_log
            WHERE id > ?
            """,
            (start_cmd_id,),
        ).fetchone()
        commands_sent = int(cmd_row["total"]) if cmd_row else 0
        command_failures = int(cmd_row["fails"]) if cmd_row else 0
        failure_rate = round(float(command_failures) / float(commands_sent), 4) if commands_sent > 0 else 0.0

        heals_cast = max(0, self._heals_cast - int(baseline.get("heals_cast_base") or 0))
        consumables_used = max(0, self._consumables_used - int(baseline.get("consumables_used_base") or 0))
        timeouts = max(0, self._timeouts - int(baseline.get("timeouts_base") or 0))

        hours = max(duration_sec, 1e-6) / 3600.0 if duration_sec > 0.0 else (1.0 / 3600.0)
        xp_per_hour = round(float(xp_gained) / hours, 2)
        gold_per_hour = round(float(gold_gained) / hours, 2)
        copper_per_hour = round(float(copper_gained) / hours, 2)
        kills_per_hour = round(float(kills) / hours, 2)

        raw_log_end_id = self._max_table_id("raw_logs")
        updated_summary = {
            **baseline,
            "end_clock": now_clock,
            "end_copper": end_copper,
            "end_gold": end_gold,
            "combat_xp": combat_xp,
            "state_xp_delta": state_xp_delta,
            "telemetry_source": telemetry_source,
            "clean_encounters": clean_encounters,
            "confounded_encounters": confounded_encounters,
        }

        self.db.update_run(
            target_id,
            end_level=end_lvl,
            end_xp=end_xp,
            xp_gained=xp_gained,
            gold_gained=gold_gained,
            copper_gained=copper_gained,
            kills=kills,
            deaths=deaths,
            flees=flees,
            heals_cast=heals_cast,
            consumables_used=consumables_used,
            commands_sent=commands_sent,
            command_failures=command_failures,
            command_failure_rate=failure_rate,
            timeouts=timeouts,
            duration_sec=round(duration_sec, 3),
            xp_per_hour=xp_per_hour,
            gold_per_hour=gold_per_hour,
            copper_per_hour=copper_per_hour,
            kills_per_hour=kills_per_hour,
            raw_log_end_id=raw_log_end_id,
            outcome=outcome,
            analyzed=1,
            summary_json=updated_summary,
            ended_at=now_iso,
        )
        if self.active_run_id == target_id:
            self.active_run_id = None
        return self.db.get_run(target_id)

    # ------------------------------------------------------------------
    # 2. Death-Cause Analysis & Automatic Tactical Tuning
    # ------------------------------------------------------------------
    def get_tactical_thresholds(
        self,
        *,
        mob_name: Optional[str] = None,
        area: Optional[str] = None,
    ) -> dict[str, Any]:
        """Merge global -> area:<name> -> mob:<name> tactical overrides and adaptive_params."""
        st = self.db.get_character_state()
        ad = self.db.get_merged_adaptive_params(
            mob_name=mob_name, area=area, class_name=st.get("class_name")
        )
        heal_hp_pct = float(ad.get("heal_hp_pct") or 0.55)
        flee_hp_pct = float(ad.get("flee_hp_pct") or 0.35)
        ad_extra = ad.get("extra") or {}
        pre_buff_required = bool(ad_extra.get("pre_buff_required", False))
        require_full_hp_before_pull = False
        matched_scopes: list[str] = list(ad.get("matched_scopes") or [])

        candidate_keys = ["global"]
        if area and str(area).strip():
            candidate_keys.append(f"area:{str(area).strip()}")
        if mob_name and str(mob_name).strip():
            candidate_keys.append(f"mob:{str(mob_name).strip()}")

        for sk in candidate_keys:
            ov = self.db.get_tactical_override(sk)
            if not ov:
                continue
            if str(ov["scope_key"]) not in matched_scopes:
                matched_scopes.append(str(ov["scope_key"]))
            if ov.get("heal_hp_pct") is not None:
                heal_hp_pct = max(heal_hp_pct, float(ov["heal_hp_pct"]))
            if ov.get("flee_hp_pct") is not None:
                flee_hp_pct = max(flee_hp_pct, float(ov["flee_hp_pct"]))
            if ov.get("pre_buff_required"):
                pre_buff_required = True
            if ov.get("require_full_hp_before_pull"):
                require_full_hp_before_pull = True

        return {
            "heal_hp_pct": round(heal_hp_pct, 4),
            "flee_hp_pct": round(flee_hp_pct, 4),
            "rest_hp_mult": float(ad.get("rest_hp_mult") or 1.4),
            "preferred_style": ad.get("preferred_style"),
            "ooc_heal_priority": bool(ad_extra.get("ooc_heal_priority", False)),
            "pre_buff_required": pre_buff_required,
            "require_full_hp_before_pull": require_full_hp_before_pull,
            "matched_scopes": matched_scopes,
        }

    def analyze_death(
        self,
        *,
        mob_name: Optional[str] = None,
        room_key: Optional[str] = None,
        room_vnum: Optional[int] = None,
        area: Optional[str] = None,
        hp_before: Optional[int] = None,
        hp_max: Optional[int] = None,
        expected_burst: Optional[int] = None,
        observed_burst: Optional[int] = None,
        bp_at_death: Optional[int] = None,
        enemy_count: int = 1,
        recent_lines: Optional[list[str]] = None,
        rounds: Optional[int] = None,
        actions_taken: Optional[list[str]] = None,
        notes: Optional[str] = None,
    ) -> dict[str, Any]:
        st = self.db.get_character_state()
        eff_char = st.get("char_name")
        eff_cls = st.get("class_name")
        eff_lvl = st.get("level")
        run_context: Optional[dict[str, Any]] = None
        if self.active_run_id is not None and eff_char and eff_cls:
            run_row = self.db.get_run(self.active_run_id)
            if (
                run_row
                and str(run_row.get("char_name") or "").strip().lower() == str(eff_char).strip().lower()
                and str(run_row.get("class_name") or "").strip().lower() == str(eff_cls).strip().lower()
            ):
                try:
                    candidate = json.loads(run_row.get("summary_json") or "{}")
                    if isinstance(candidate, dict):
                        run_context = candidate
                except Exception:
                    run_context = None
        eff_rkey = room_key or st.get("room_key")
        eff_vnum = room_vnum if room_vnum is not None else st.get("room_vnum")
        eff_area = area or st.get("room_area")
        eff_hp_max: Optional[int] = None
        for cand in (hp_max, st.get("hp_max")):
            if cand is not None and int(cand) > 0:
                eff_hp_max = int(cand)
                break
        eff_bp = bp_at_death
        res_type = str(st.get("resource_type") or "").lower()
        if eff_bp is None and (res_type == "bp" or (eff_cls or "").lower() in ("vampire", "demon")):
            eff_bp = st.get("resource_cur")

        raw_start_id = run_context.get("start_raw_id") if run_context else None
        if raw_start_id is not None:
            raw_rows = self.db.conn.execute(
                "SELECT plain_text FROM raw_logs WHERE id > ? ORDER BY id DESC LIMIT 40",
                (int(raw_start_id),),
            ).fetchall()
            raw_texts = list(reversed([str(r["plain_text"]) for r in raw_rows]))
        else:
            raw_texts = []
        if recent_lines:
            raw_texts.extend(str(x) for x in recent_lines)
        joined_raw = "\n".join(raw_texts)

        cmd_start_id = run_context.get("start_cmd_id") if run_context else None
        if cmd_start_id is not None:
            cmd_rows = self.db.conn.execute(
                """SELECT command, outcome, response_excerpt FROM command_log
                   WHERE id > ? ORDER BY id DESC LIMIT 20""",
                (int(cmd_start_id),),
            ).fetchall()
            cmds = [dict(r) for r in cmd_rows]
        else:
            cmds = []

        char_key = str(eff_char or "").strip().lower()
        class_key = str(eff_cls or "").strip().lower()
        latest_enc: Optional[dict[str, Any]] = None
        if char_key and class_key:
            enc_columns = {
                row["name"] for row in self.db.conn.execute("PRAGMA table_info(mob_encounters)").fetchall()
            }
            if {"char_key", "class_key"}.issubset(enc_columns):
                enc_clauses = ["char_key = ?", "class_key = ?"]
                enc_params: list[Any] = [char_key, class_key]
                enc_start_id = run_context.get("start_encounter_id") if run_context else None
                if enc_start_id is not None:
                    enc_clauses.append("id > ?")
                    enc_params.append(int(enc_start_id))
                latest_encounter_row = self.db.conn.execute(
                    "SELECT * FROM mob_encounters WHERE " + " AND ".join(enc_clauses)
                    + " ORDER BY utc_epoch DESC, id DESC LIMIT 1",
                    tuple(enc_params),
                ).fetchone()
                latest_enc = dict(latest_encounter_row) if latest_encounter_row else None

        latest_combat_d: Optional[dict[str, Any]] = None
        round_events: list[dict[str, Any]] = []
        enc_rounds: list[dict[str, Any]] = []
        measurement_confidence: Optional[str] = None
        burst_confounded = False
        if latest_enc is not None:
            enc_id = int(latest_enc["id"])
            round_events = self.db.get_combat_round_events(encounter_id=enc_id)
            enc_rounds = self.db.get_combat_rounds(encounter_id=enc_id)
            mc_raw = latest_enc.get("measurement_confidence")
            measurement_confidence = str(mc_raw).strip().lower() if mc_raw else None
            eff_mob = mob_name or latest_enc.get("mob_name")
            eff_rounds = rounds if rounds is not None else int(latest_enc.get("rounds") or len(enc_rounds) or 0)
        else:
            latest_combat_d = None
            if char_key and class_key:
                combat_columns = {
                    row["name"] for row in self.db.conn.execute("PRAGMA table_info(combat_logs)").fetchall()
                }
                if {"char_key", "class_key"}.issubset(combat_columns):
                    combat_clauses = ["char_key = ?", "class_key = ?"]
                    combat_params: list[Any] = [char_key, class_key]
                    combat_start_id = run_context.get("start_combat_id") if run_context else None
                    if combat_start_id is not None:
                        combat_clauses.append("id > ?")
                        combat_params.append(int(combat_start_id))
                    latest_combat = self.db.conn.execute(
                        "SELECT * FROM combat_logs WHERE " + " AND ".join(combat_clauses)
                        + " ORDER BY id DESC LIMIT 1",
                        tuple(combat_params),
                    ).fetchone()
                    latest_combat_d = dict(latest_combat) if latest_combat else None
            eff_mob = mob_name or (latest_combat_d.get("mob_name") if latest_combat_d else None)
            eff_rounds = rounds if rounds is not None else (int(latest_combat_d["rounds"]) if latest_combat_d else 0)

        eff_expected = expected_burst
        if eff_expected is None and eff_mob:
            ds = self.db.get_mob_danger_stats(eff_mob)
            if ds and ds.get("max_burst") is not None:
                eff_expected = int(ds["max_burst"])

        eff_observed = observed_burst
        if eff_observed is None:
            if latest_enc is not None:
                if measurement_confidence in ("clean", "partial"):
                    if latest_enc.get("clean_max_burst") is not None:
                        eff_observed = int(latest_enc["clean_max_burst"])
                    elif latest_enc.get("clean_damage_taken") is not None:
                        eff_observed = int(latest_enc["clean_damage_taken"])
                elif measurement_confidence in ("confounded", "unmeasured"):
                    burst_confounded = True
                elif int(latest_enc.get("confounded_rounds_count") or 0) == 0:
                    if latest_enc.get("max_burst") is not None:
                        eff_observed = int(latest_enc["max_burst"])
                    elif latest_enc.get("damage_taken") is not None:
                        eff_observed = int(latest_enc["damage_taken"])
                else:
                    burst_confounded = True
            elif latest_combat_d:
                eff_observed = int(latest_combat_d.get("damage_taken") or 0)

        room_row = self.db.get_room(eff_rkey) if eff_rkey else None
        entry_ctx = self.db.get_class_kv("last_room_entry")

        # Determine root cause cleanly in strict priority order
        flee_cmd_failed = any(
            str(c["command"]).strip().lower() == "flee" and str(c["outcome"]).lower() != "ok"
            for c in cmds
        )
        flee_text_failed = bool(_FLEE_FAIL_RE.search(joined_raw))
        aggro_room = bool(
            (room_row and room_row.get("aggro_on_entry"))
            or (isinstance(entry_ctx, dict) and entry_ctx.get("round_open") and eff_rounds <= 1)
        )
        uses_bp = res_type == "bp" or (eff_cls or "").lower() in ("vampire", "demon")
        bp_zero = bool(
            (uses_bp and eff_bp is not None and int(eff_bp) <= 0)
            or _BP_DEATH_RE.search(joined_raw)
        )
        zap_hit = bool(_ZAP_DEATH_RE.search(joined_raw))
        dot_hit = bool(
            _DOT_STATUS_RE.search(joined_raw)
            or (latest_enc is not None and bool(latest_enc.get("dot_damage_observed")))
            or any(str(ev.get("category") or "") == "dot_damage" for ev in round_events)
        )

        # Check multi-enemy evidence from Phase 2C events first, falling back to legacy combat_events
        incoming_actors: set[str] = set()
        if round_events:
            for ev in round_events:
                cat = str(ev.get("category") or "")
                ekind = str(ev.get("event_kind") or "")
                if cat in ("player_damage_received", "miss", "dodge", "parry", "block") or ekind == "incoming":
                    cand_actor = ev.get("attributed_mob") or ev.get("actor")
                    if cand_actor and str(cand_actor).strip().lower() not in ("you", "player", ""):
                        incoming_actors.add(str(cand_actor).strip().lower())
            for r_obj in enc_rounds:
                try:
                    ops = json.loads(r_obj.get("opponents_json") or "[]")
                except Exception:
                    ops = []
                for op in ops:
                    if op and str(op).strip():
                        incoming_actors.add(str(op).strip().lower())
        elif latest_enc is None and run_context is not None:
            event_start_id = run_context.get("start_combat_event_id")
            if event_start_id is not None:
                combat_evts = self.db.conn.execute(
                    """SELECT event_type, actor FROM combat_events
                       WHERE id > ? ORDER BY id DESC LIMIT 20""",
                    (int(event_start_id),),
                ).fetchall()
                incoming_actors = {
                    str(r["actor"]).strip().lower()
                    for r in combat_evts
                    if r["event_type"] == "incoming" and r["actor"]
                }
        outnumbered = (
            enemy_count >= 2
            or len(incoming_actors) >= 2
            or bool(latest_enc is not None and latest_enc.get("multi_opponent_observed"))
        )

        burst_oneshot = bool(
            (
                eff_hp_max is not None
                and eff_observed is not None
                and eff_observed >= max(1, int(eff_hp_max * 0.45))
            )
            or (
                hp_before is not None
                and int(hp_before) > 0
                and eff_observed is not None
                and int(eff_observed) >= int(hp_before)
                and eff_rounds <= 2
            )
            or (
                eff_hp_max is not None
                and eff_expected is not None
                and eff_expected >= max(1, int(eff_hp_max * 0.45))
                and eff_rounds <= 2
            )
        )

        actions_list = list(actions_taken or [])
        if not actions_list and round_events:
            seen_acts: list[str] = []
            for ev in round_events:
                if str(ev.get("category") or "") not in ("player_damage_dealt", "skill_failure", "affect"):
                    continue
                act_label = ev.get("attack")
                if not act_label and ev.get("extra_json"):
                    try:
                        ex_d = json.loads(ev["extra_json"])
                        act_label = ex_d.get("command") or ex_d.get("skill")
                    except Exception:
                        act_label = None
                if act_label and str(act_label) not in seen_acts:
                    seen_acts.append(str(act_label))
            actions_list = seen_acts
        elif not actions_list and latest_combat_d:
            try:
                actions_list = json.loads(latest_combat_d.get("actions_json") or "[]")
            except Exception:
                actions_list = []

        if bp_zero:
            primary_cause = "bp_zero_fatal"
        elif zap_hit:
            primary_cause = "alignment_zap"
        elif flee_cmd_failed or flee_text_failed:
            primary_cause = "flee_failed_or_blocked"
        elif aggro_room:
            primary_cause = "aggro_on_entry"
        elif outnumbered:
            primary_cause = "outnumbered_adds"
        elif dot_hit:
            primary_cause = "status_dot"
        elif burst_oneshot:
            primary_cause = "burst_oneshot"
        else:
            primary_cause = "missed_heal_window"

        recommendations: list[str] = []
        heal_target: Optional[float] = None
        flee_target: Optional[float] = None
        pre_buff: Optional[bool] = None
        full_hp: Optional[bool] = None

        if primary_cause == "bp_zero_fatal":
            flee_target = 0.45
            full_hp = True
            recommendations = [
                "Maintain strict bp safety buffer before every combat action.",
                "Trigger early blood refill before pulling or fleeing below buffer.",
            ]
        elif primary_cause == "alignment_zap":
            recommendations = [
                "Inspect item restrictions / alignment before equipping loot.",
                "Restore prior safe gear when zapped.",
            ]
        elif primary_cause == "flee_failed_or_blocked":
            heal_target = 0.70
            flee_target = 0.50
            pre_buff = True
            recommendations = [
                "Raise flee threshold and carry Nestor recall book / word of recall escape.",
                "Heal earlier in combat before entering emergency flee range.",
            ]
        elif primary_cause == "aggro_on_entry":
            heal_target = 0.70
            flee_target = 0.50
            pre_buff = True
            full_hp = True
            recommendations = [
                "Flag room aggro_on_entry; avoid blind entry and require full HP + pre-buffs.",
            ]
            if eff_rkey:
                self.db.flag_room_dangerous(eff_rkey, f"aggro_on_entry_death:{eff_mob or 'unknown'}")
        elif primary_cause == "outnumbered_adds":
            heal_target = 0.65
            flee_target = 0.48
            full_hp = True
            recommendations = [
                "Flee earlier when adds arrive (enemy_count >= 2).",
                "Require full HP before pulling in multi-mob rooms.",
            ]
        elif primary_cause == "status_dot":
            heal_target = 0.65
            flee_target = 0.42
            pre_buff = True
            recommendations = [
                "Cure poison/bleed/blind debuffs promptly and raise combat heal threshold.",
            ]
        elif primary_cause == "burst_oneshot":
            heal_target = 0.75
            flee_target = 0.55
            pre_buff = True
            full_hp = True
            recommendations = [
                f"Raise heal threshold to 75% and flee threshold to 55% vs {eff_mob or 'burst mob'}.",
                "Require pre-combat buffs and full HP before pull.",
            ]
        else:  # missed_heal_window
            heal_target = 0.68
            flee_target = 0.45
            pre_buff = True
            recommendations = [
                "Cast heal spell or use healing consumable earlier (~68% HP) before emergency range.",
                "Ensure OOC heal runs before resting/next fight.",
            ]

        override_scope: Optional[str] = None
        if primary_cause != "alignment_zap":
            if eff_mob and str(eff_mob).strip():
                override_scope = f"mob:{str(eff_mob).strip().lower()}"
            elif eff_area and str(eff_area).strip():
                override_scope = f"area:{str(eff_area).strip().lower()}"
            else:
                override_scope = "global"

            prev_ov = self.db.get_tactical_override(override_scope)
            if prev_ov:
                if heal_target is not None and prev_ov.get("heal_hp_pct") is not None:
                    heal_target = min(0.85, max(heal_target, float(prev_ov["heal_hp_pct"]) + 0.05))
                if flee_target is not None and prev_ov.get("flee_hp_pct") is not None:
                    flee_target = min(0.75, max(flee_target, float(prev_ov["flee_hp_pct"]) + 0.05))

            self.db.upsert_tactical_override(
                override_scope,
                heal_hp_pct=heal_target,
                flee_hp_pct=flee_target,
                pre_buff_required=pre_buff,
                require_full_hp_before_pull=full_hp,
                notes=f"Auto-tuned from death ({primary_cause}): {notes or eff_mob or 'combat'}",
            )

        evidence = {
            "enemy_count": enemy_count,
            "incoming_actors": sorted(incoming_actors),
            "rounds": eff_rounds,
            "flee_cmd_failed": flee_cmd_failed,
            "flee_text_failed": flee_text_failed,
            "aggro_room": aggro_room,
            "bp_zero": bp_zero,
            "zap_hit": zap_hit,
            "dot_hit": dot_hit,
            "burst_oneshot": burst_oneshot,
            "burst_confounded": burst_confounded,
            "measurement_confidence": measurement_confidence,
            "encounter_id": int(latest_enc["id"]) if latest_enc is not None else None,
            "telemetry_source": "phase2c" if latest_enc is not None else "legacy_combat_logs",
            "actions_taken": actions_list[-10:],
            "notes": notes,
        }

        analysis_id = self.db.insert_death_analysis(
            run_id=self.active_run_id,
            ts=utc_now_iso(),
            char_name=eff_char,
            class_name=eff_cls,
            level=int(eff_lvl) if eff_lvl is not None else None,
            mob_name=eff_mob,
            room_key=eff_rkey,
            room_vnum=int(eff_vnum) if eff_vnum is not None else None,
            area=eff_area,
            hp_before=int(hp_before) if hp_before is not None else None,
            hp_max=eff_hp_max,
            expected_burst=int(eff_expected) if eff_expected is not None else None,
            observed_burst=int(eff_observed) if eff_observed is not None else None,
            bp_at_death=int(eff_bp) if eff_bp is not None else None,
            primary_cause=primary_cause,
            evidence=evidence,
            recommendations=recommendations,
            override_applied=override_scope,
        )

        return {
            "id": analysis_id,
            "primary_cause": primary_cause,
            "mob_name": eff_mob,
            "area": eff_area,
            "override_applied": override_scope,
            "heal_hp_pct": heal_target,
            "flee_hp_pct": flee_target,
            "pre_buff_required": pre_buff,
            "require_full_hp_before_pull": full_hp,
            "recommendations": recommendations,
            "evidence": evidence,
        }

    # ------------------------------------------------------------------
    # 3. Bounded Transient Log Retention (NEVER touches permanent data or un-analyzed runs)
    # ------------------------------------------------------------------
    def prune_transient_logs(
        self, caps: Optional[dict[str, int]] = None
    ) -> dict[str, int]:
        effective_caps = {**self.retention_caps, **(caps or {})}

        unanalyzed_rows = self.db.conn.execute(
            "SELECT raw_log_start_id, started_at FROM runs WHERE analyzed = 0"
        ).fetchall()
        start_ids = [
            int(r["raw_log_start_id"])
            for r in unanalyzed_rows
            if r["raw_log_start_id"] is not None
        ]
        min_raw_start_id = min(start_ids) if start_ids else None
        start_ts = [str(r["started_at"]) for r in unanalyzed_rows if r["started_at"]]
        earliest_unanalyzed_ts = min(start_ts) if start_ts else None

        deleted: dict[str, int] = {}
        for table in _TRANSIENT_LOG_TABLES:
            if table in PERMANENT_TABLES:
                continue
            cap = int(effective_caps.get(table, 0))
            if cap <= 0:
                deleted[table] = 0
                continue

            cutoff_row = self.db.conn.execute(
                f"SELECT id FROM {table} ORDER BY id DESC LIMIT 1 OFFSET ?",
                (cap - 1,),
            ).fetchone()
            if not cutoff_row:
                deleted[table] = 0
                continue
            cutoff_id = int(cutoff_row["id"])

            if table == "raw_logs" and min_raw_start_id is not None:
                cur = self.db.conn.execute(
                    "DELETE FROM raw_logs WHERE id < ? AND id <= ?",
                    (cutoff_id, min_raw_start_id),
                )
            elif earliest_unanalyzed_ts is not None:
                cur = self.db.conn.execute(
                    f"DELETE FROM {table} WHERE id < ? AND ts < ?",
                    (cutoff_id, earliest_unanalyzed_ts),
                )
            else:
                cur = self.db.conn.execute(
                    f"DELETE FROM {table} WHERE id < ?",
                    (cutoff_id,),
                )
            deleted[table] = int(cur.rowcount or 0)

        self.db.conn.commit()
        return deleted
