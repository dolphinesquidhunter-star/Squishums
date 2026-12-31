"""Closed-loop self-learning, controlled experimentation & goal re-evaluation (Python 3.10+ stdlib only)."""

from __future__ import annotations

import hashlib
import json
import math
import re
import time
from datetime import datetime, timezone
from typing import Any, Callable, Optional

from dod_bot_pkg.db import (
    BotDatabase,
    normalize_mob_identity,
    parse_utc_iso_any as _parse_utc_iso,
    utc_now_iso,
    valid_utc_epoch as _valid_utc_epoch,
)
from dod_bot_pkg.equipment import CASTER_CLASSES, get_class_stat_weights
from dod_bot_pkg.quest_catalog import QuestCatalogManager
from dod_bot_pkg.world_intelligence import compute_sample_stats, evaluate_controlled_hypothesis

_UTC_EPOCH_FLOOR: float = 1_000_000_000.0
_FAKE_UTC_OFFSET: float = 1_700_000_000.0

_STRATEGY_PARAM_BOUNDS: dict[str, tuple[float, float]] = {
    "rest_hp_mult": (1.05, 2.50),
    "heal_hp_pct": (0.25, 0.90),
    "flee_hp_pct": (0.15, 0.70),
    "buff_refresh_margin_sec": (10.0, 90.0),
}

_OOC_HEAL_SPELLS: tuple[str, ...] = (
    "restoration",
    "heal",
    "cure critical",
    "cure serious",
    "cure light",
)
_PRE_BUFF_SPELLS: tuple[str, ...] = (
    "sanctuary",
    "armor",
    "bless",
    "shield",
    "stone skin",
    "iceshield",
    "fireshield",
    "protection",
)


class SelfImprover:
    """Observe -> Hypothesize -> Trial -> Evaluate -> Keep/Revert engine + blocked-goal rechecker."""

    def __init__(
        self,
        db: BotDatabase,
        *,
        equipment: Optional[Any] = None,
        survival: Optional[Any] = None,
        combat: Optional[Any] = None,
        bosses: Optional[Any] = None,
        quests: Optional[Any] = None,
        quest_catalog: Optional[Any] = None,
        run_analyzer: Optional[Any] = None,
        catalogue: Optional[Any] = None,
        knowledge: Optional[Any] = None,
        world_intel: Optional[Any] = None,
        clock: Optional[Callable[[], float]] = None,
        cooldown_sec: float = 1800.0,
        default_target_samples: int = 5,
        min_replications: int = 2,
        wall_clock: Optional[Callable[[], float]] = None,
    ) -> None:
        self.db = db
        self.equipment = equipment
        self.survival = survival
        self.combat = combat
        self.bosses = bosses
        self.quests = quests
        self.quest_catalog = quest_catalog
        self.run_analyzer = run_analyzer
        self.catalogue = catalogue
        self.knowledge = knowledge
        self.world_intel = world_intel
        self._monotonic_clock = clock
        self._clock = clock or time.monotonic
        self._wall_clock = wall_clock
        self.cooldown_sec = float(cooldown_sec)
        self.default_target_samples = max(1, int(default_target_samples))
        self.min_replications = max(1, int(min_replications))

    def _now_utc(self) -> float:
        if self._wall_clock is not None:
            return float(self._wall_clock())
        if self._monotonic_clock is None or self._monotonic_clock is time.monotonic:
            return float(time.time())
        val = float(self._clock())
        if val >= _UTC_EPOCH_FLOOR:
            return val
        return _FAKE_UTC_OFFSET + val

    # ------------------------------------------------------------------
    # Internal Helpers: Window Queries, Cursors, Cooldowns, Scoring
    # ------------------------------------------------------------------
    @staticmethod
    def _parse_scope(scope: str) -> tuple[Optional[str], Optional[str]]:
        sc = scope.strip()
        if sc.lower().startswith("character_class:") and "|" in sc:
            sc = sc.split("|", 1)[1].strip()
        low = sc.lower()
        if low.startswith("area:"):
            return sc.split(":", 1)[1].strip(), None
        if low.startswith("mob:"):
            return None, sc.split(":", 1)[1].strip()
        return None, None

    def _query_combat_logs(
        self,
        *,
        scope: str = "global",
        after_id: Optional[int] = None,
        limit: Optional[int] = None,
        newest_first: bool = False,
        source_mode: str = "auto",
    ) -> list[dict[str, Any]]:
        """Query Phase 2C mob_encounters + combat_rounds first, falling back to combat_logs if absent."""
        area_filter, mob_filter = self._parse_scope(scope)

        state = self.db.get_character_state()
        char_key = str(state.get("char_name") or "").strip().lower()
        class_key = str(state.get("class_name") or "").strip().lower()
        if not char_key or not class_key:
            return []

        def _query_phase2c() -> list[dict[str, Any]]:
            columns = {r["name"] for r in self.db.conn.execute("PRAGMA table_info(mob_encounters)").fetchall()}
            if not {"char_key", "class_key"}.issubset(columns):
                return []
            clauses: list[str] = ["char_key = ?", "class_key = ?"]
            params: list[Any] = [char_key, class_key]
            if after_id is not None:
                clauses.append("id > ?")
                params.append(int(after_id))
            if area_filter:
                clauses.append("LOWER(COALESCE(area, '')) = LOWER(?)")
                params.append(area_filter)
            if mob_filter:
                norm_m, _, _ = normalize_mob_identity(mob_filter)
                clauses.append("(norm_mob_name = ? OR LOWER(mob_name) = LOWER(?))")
                params.extend([norm_m, mob_filter])
            where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
            order = "DESC" if newest_first else "ASC"
            sql = f"SELECT * FROM mob_encounters {where} ORDER BY id {order}"
            if limit is not None:
                sql += " LIMIT ?"
                params.append(int(limit))
            enc_rows = [dict(r) for r in self.db.conn.execute(sql, tuple(params)).fetchall()]
            if not enc_rows:
                return []
            if newest_first:
                enc_rows.reverse()

            enc_ids = [int(r["id"]) for r in enc_rows]
            placeholders = ",".join("?" for _ in enc_ids)
            res_by_enc: dict[int, int] = {}
            for rr in self.db.conn.execute(
                f"""
                SELECT encounter_id,
                       COALESCE(SUM(CASE WHEN res_delta < 0 THEN -res_delta ELSE 0 END), 0) AS used_res
                FROM combat_rounds
                WHERE encounter_id IN ({placeholders})
                GROUP BY encounter_id
                """,
                tuple(enc_ids),
            ).fetchall():
                if rr["encounter_id"] is not None:
                    res_by_enc[int(rr["encounter_id"])] = int(rr["used_res"] or 0)

            out: list[dict[str, Any]] = []
            for r in enc_rows:
                eid = int(r["id"])
                raw_outcome = str(r.get("outcome") or "").strip().lower()
                mapped_res = "fled" if raw_outcome == "flee" else raw_outcome
                mc_raw = r.get("measurement_confidence")
                mc_str = str(mc_raw).strip().lower() if mc_raw else ""
                conf_rounds = int(r.get("confounded_rounds_count") or 0)

                if mc_str in ("clean", "partial") and r.get("clean_damage_taken") is not None:
                    is_clean_dmg = True
                    eff_dmg: Optional[int] = int(r["clean_damage_taken"])
                    eff_burst: Optional[int] = (
                        int(r["clean_max_burst"])
                        if r.get("clean_max_burst") is not None
                        else eff_dmg
                    )
                elif mc_str in ("confounded", "unmeasured"):
                    is_clean_dmg = False
                    eff_dmg = None
                    eff_burst = None
                elif mc_str == "" and conf_rounds == 0 and r.get("damage_taken") is not None:
                    is_clean_dmg = True
                    eff_dmg = int(r["damage_taken"])
                    eff_burst = int(r["max_burst"]) if r.get("max_burst") is not None else eff_dmg
                else:
                    is_clean_dmg = False
                    eff_dmg = None
                    eff_burst = None

                out.append(
                    {
                        "id": eid,
                        "telemetry_source": "phase2c",
                        "mob_name": r.get("mob_name"),
                        "area": r.get("area"),
                        "result": mapped_res,
                        "xp_gained": int(r.get("xp_gained") or 0),
                        "time_to_kill_sec": r.get("duration_sec"),
                        "resource_used": res_by_enc.get(eid, 0),
                        "damage_taken": eff_dmg,
                        "clean_damage_taken": r.get("clean_damage_taken"),
                        "clean_max_burst": eff_burst,
                        "measurement_confidence": mc_str or None,
                        "confounded_rounds_count": conf_rounds,
                        "is_clean_damage": is_clean_dmg,
                    }
                )
            return out

        def _query_legacy() -> list[dict[str, Any]]:
            columns = {r["name"] for r in self.db.conn.execute("PRAGMA table_info(combat_logs)").fetchall()}
            if not {"char_key", "class_key"}.issubset(columns):
                return []
            clauses: list[str] = ["char_key = ?", "class_key = ?"]
            params: list[Any] = [char_key, class_key]
            if after_id is not None:
                clauses.append("id > ?")
                params.append(int(after_id))
            if area_filter:
                clauses.append("LOWER(area) = LOWER(?)")
                params.append(area_filter)
            if mob_filter:
                clauses.append("LOWER(mob_name) = LOWER(?)")
                params.append(mob_filter)
            where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
            order = "DESC" if newest_first else "ASC"
            sql = f"SELECT * FROM combat_logs {where} ORDER BY id {order}"
            if limit is not None:
                sql += " LIMIT ?"
                params.append(int(limit))
            rows = [dict(r) for r in self.db.conn.execute(sql, tuple(params)).fetchall()]
            if newest_first:
                rows.reverse()
            for r in rows:
                r.setdefault("telemetry_source", "legacy_combat_logs")
                r.setdefault("is_clean_damage", True)
            return rows

        mode = source_mode.strip().lower()
        if mode == "phase2c":
            return _query_phase2c()
        if mode == "legacy":
            return _query_legacy()
        p2c = _query_phase2c()
        if p2c:
            return p2c
        return _query_legacy()

    def _max_table_id(self, table_name: str) -> int:
        row = self.db.conn.execute(
            f"SELECT COALESCE(MAX(id), 0) AS m FROM {table_name}"
        ).fetchone()
        return int(row["m"]) if row else 0

    def _query_rest_duration(
        self,
        *,
        after_id: Optional[int] = None,
        before_or_eq_id: Optional[int] = None,
        limit_rows: Optional[int] = None,
    ) -> float:
        state = self.db.get_character_state()
        char_key = str(state.get("char_name") or "").strip().lower()
        class_key = str(state.get("class_name") or "").strip().lower()
        if not char_key or not class_key:
            return 0.0
        columns = {r["name"] for r in self.db.conn.execute("PRAGMA table_info(perf_metrics)").fetchall()}
        if not {"char_key", "class_key"}.issubset(columns):
            return 0.0
        clauses = ["LOWER(metric_type) = 'rest'", "char_key = ?", "class_key = ?"]
        params: list[Any] = [char_key, class_key]
        if after_id is not None:
            clauses.append("id > ?")
            params.append(int(after_id))
        if before_or_eq_id is not None:
            clauses.append("id <= ?")
            params.append(int(before_or_eq_id))
        where = " AND ".join(clauses)
        if limit_rows is not None:
            row = self.db.conn.execute(
                f"""
                SELECT COALESCE(SUM(duration_sec), 0.0) AS tot
                FROM (
                    SELECT duration_sec FROM perf_metrics
                    WHERE {where}
                    ORDER BY id DESC LIMIT ?
                )
                """,
                (*params, int(limit_rows)),
            ).fetchone()
        else:
            row = self.db.conn.execute(
                f"SELECT COALESCE(SUM(duration_sec), 0.0) AS tot FROM perf_metrics WHERE {where}",
                tuple(params),
            ).fetchone()
        return float(row["tot"] or 0.0) if row else 0.0

    @staticmethod
    def _compute_window_metrics(
        logs: list[dict[str, Any]],
        *,
        rest_sec: float = 0.0,
        hp_max: Optional[int] = None,
    ) -> dict[str, Any]:
        n = len(logs)
        if n == 0:
            return {
                "samples": 0,
                "victories": 0,
                "deaths": 0,
                "flees": 0,
                "death_rate": 0.0,
                "survival_rate": 1.0,
                "clean_win_rate": 1.0,
                "xp_per_min": 0.0,
                "avg_ttk": 0.0,
                "avg_dmg": 0.0,
                "max_dmg": 0,
                "clean_damage_samples": 0,
                "confounded_samples": 0,
                "resource_efficiency": 0.0,
                "score": 0.0,
                "near_flee_hits": 0,
            }
        victories = sum(1 for r in logs if str(r.get("result") or "").lower() == "victory")
        deaths = sum(1 for r in logs if str(r.get("result") or "").lower() == "death")
        flees = sum(
            1 for r in logs if str(r.get("result") or "").lower() in ("flee", "fled", "recalled")
        )
        total_xp = sum(max(0, int(r.get("xp_gained") or 0)) for r in logs)
        total_ttk = sum(max(0.5, float(r.get("time_to_kill_sec") or 1.0)) for r in logs)
        total_res = sum(max(0, int(r.get("resource_used") or 0)) for r in logs)

        clean_damages: list[int] = []
        confounded_samples = 0
        for r in logs:
            if r.get("telemetry_source") == "phase2c" and not r.get("is_clean_damage"):
                confounded_samples += 1
                continue
            dmg_raw = r.get("damage_taken")
            if dmg_raw is None:
                confounded_samples += 1
                continue
            clean_damages.append(max(0, int(dmg_raw)))

        avg_dmg = (sum(clean_damages) / float(len(clean_damages))) if clean_damages else 0.0
        max_dmg = max(clean_damages) if clean_damages else 0
        avg_ttk = total_ttk / float(n)

        effective_sec = max(1.0, total_ttk + max(0.0, float(rest_sec)))
        xp_per_min = float(total_xp) / (effective_sec / 60.0)
        survival_rate = float(n - deaths) / float(n)
        clean_win_rate = float(victories) / float(n)
        death_rate = float(deaths) / float(n)
        resource_eff = float(total_xp) / max(1.0, float(total_res or n))

        death_mult = 1.0 if deaths == 0 else max(0.05, 0.30**deaths)
        flee_mult = 1.0 - min(0.50, 0.15 * flees)
        score = (
            xp_per_min * (0.40 + 0.60 * clean_win_rate) * death_mult * flee_mult
        ) + min(50.0, resource_eff * 0.10)

        return {
            "samples": n,
            "victories": victories,
            "deaths": deaths,
            "flees": flees,
            "death_rate": round(death_rate, 4),
            "survival_rate": round(survival_rate, 4),
            "clean_win_rate": round(clean_win_rate, 4),
            "xp_per_min": round(xp_per_min, 3),
            "avg_ttk": round(avg_ttk, 3),
            "avg_dmg": round(avg_dmg, 2),
            "max_dmg": int(max_dmg),
            "clean_damage_samples": len(clean_damages),
            "confounded_samples": confounded_samples,
            "resource_efficiency": round(resource_eff, 3),
            "score": round(score, 4),
            "hp_max": int(hp_max or 0),
        }

    def _cooldown_key(self, domain: str, scope: str, hypothesis: str) -> str:
        return f"{domain.strip().lower()}:{scope.strip().lower()}:{hypothesis.strip().lower()}"

    def _is_on_cooldown(self, domain: str, scope: str, hypothesis: str) -> bool:
        row = self.db.get_adaptive_params(scope)
        if not row:
            return False
        cds = row["extra"].get("cooldowns")
        if not isinstance(cds, dict):
            return False
        key = self._cooldown_key(domain, scope, hypothesis)
        entry = cds.get(key)
        if entry is None:
            return False
        now_utc = self._now_utc()
        if isinstance(entry, dict):
            exp_utc = _valid_utc_epoch(entry.get("until_utc"))
            if exp_utc is not None:
                max_reasonable = now_utc + max(self.cooldown_sec, 0.0) + 300.0
                if exp_utc <= max_reasonable:
                    return now_utc < exp_utc
                ts_utc = _parse_utc_iso(entry.get("ts"))
                if ts_utc is not None and _UTC_EPOCH_FLOOR <= ts_utc <= now_utc + 300.0:
                    return now_utc < (ts_utc + self.cooldown_sec)
                return False
            # Legacy dict (e.g. only until_clock + ts) or corrupt until_utc:
            # NEVER interpret old monotonic until_clock as UTC timestamp.
            ts_utc = _parse_utc_iso(entry.get("ts"))
            if ts_utc is not None and _UTC_EPOCH_FLOOR <= ts_utc <= now_utc + 300.0:
                return now_utc < (ts_utc + self.cooldown_sec)
            return False
        scalar_utc = _valid_utc_epoch(entry)
        if scalar_utc is not None and scalar_utc <= now_utc + max(self.cooldown_sec, 0.0) + 300.0:
            return now_utc < scalar_utc
        return False

    def _set_cooldown(self, domain: str, scope: str, hypothesis: str) -> None:
        row = self.db.get_adaptive_params(scope)
        cds = dict((row["extra"].get("cooldowns") if row else None) or {})
        key = self._cooldown_key(domain, scope, hypothesis)
        now_utc = self._now_utc()
        cds[key] = {
            "until_utc": now_utc + self.cooldown_sec,
            "ts": datetime.fromtimestamp(now_utc, tz=timezone.utc).isoformat(),
        }
        self.db.upsert_adaptive_params(scope, extra={"cooldowns": cds})

    def _get_verified_styles(self) -> list[str]:
        if self.combat is not None and hasattr(self.combat, "get_verified_combat_styles"):
            try:
                return [str(s).lower() for s in self.combat.get_verified_combat_styles()]
            except Exception:
                return []
        return []

    def _has_verified_ooc_heal_spell(self) -> bool:
        st = self.db.get_character_state()
        cls = st.get("class_name")
        lvl = int(st.get("level") or 1)
        if not cls:
            return False
        if self.survival is not None and hasattr(self.survival, "uses_blood_points"):
            if self.survival.uses_blood_points():
                return False
        else:
            cls_low = str(cls).strip().lower()
            race_low = str(st.get("race") or "").strip().lower()
            if cls_low in ("vampire", "demon") or race_low in ("vampire", "demon"):
                return False
        return any(
            self.db.character_has_usable_skill(
                cls, sp, lvl, char_name=st.get("char_name")
            )
            for sp in _OOC_HEAL_SPELLS
        )

    def _has_verified_pre_buff(self) -> bool:
        st = self.db.get_character_state()
        cls = st.get("class_name")
        lvl = int(st.get("level") or 1)
        if cls and any(
            self.db.character_has_usable_skill(
                cls, sp, lvl, char_name=st.get("char_name")
            )
            for sp in _PRE_BUFF_SPELLS
        ):
            return True
        try:
            row = self.db.conn.execute(
                """
                SELECT COUNT(*) AS c FROM consumables
                WHERE role = 'buff' AND identified = 1 AND needs_verification = 0 AND count > 0
                """
            ).fetchone()
            return bool(row and int(row["c"]) > 0)
        except Exception:
            return False

    @staticmethod
    def _clamp_param_value(param_key: str, value: Any) -> Any:
        bounds = _STRATEGY_PARAM_BOUNDS.get(param_key)
        if bounds is None or value is None:
            return value
        lo, hi = bounds
        try:
            return round(max(lo, min(hi, float(value))), 4)
        except (TypeError, ValueError):
            return value

    def _apply_param_change(
        self,
        scope: str,
        param_key: str,
        value: Any,
        *,
        sync_tactical_override: bool = True,
    ) -> None:
        sc = scope.strip().lower()
        clamped = self._clamp_param_value(param_key, value)
        if param_key == "rest_hp_mult":
            self.db.upsert_adaptive_params(sc, rest_hp_mult=float(clamped))
        elif param_key == "heal_hp_pct":
            self.db.upsert_adaptive_params(sc, heal_hp_pct=float(clamped))
            if sync_tactical_override:
                self.db.upsert_tactical_override(
                    sc, heal_hp_pct=float(clamped), notes="SelfImprover adaptive heal_hp_pct"
                )
        elif param_key == "flee_hp_pct":
            self.db.upsert_adaptive_params(sc, flee_hp_pct=float(clamped))
            if sync_tactical_override:
                self.db.upsert_tactical_override(
                    sc, flee_hp_pct=float(clamped), notes="SelfImprover adaptive flee_hp_pct"
                )
        elif param_key == "preferred_style":
            self.db.upsert_adaptive_params(sc, preferred_style=clamped)
        elif param_key == "pre_buff_required":
            self.db.upsert_adaptive_params(sc, extra={"pre_buff_required": bool(clamped)})
            if sync_tactical_override:
                self.db.upsert_tactical_override(
                    sc,
                    pre_buff_required=bool(clamped),
                    notes="SelfImprover adaptive pre_buff_required",
                )
        elif param_key == "ooc_heal_priority":
            self.db.upsert_adaptive_params(sc, extra={"ooc_heal_priority": bool(clamped)})
        elif param_key == "buff_refresh_margin_sec":
            self.db.upsert_adaptive_params(sc, extra={"buff_refresh_margin_sec": float(clamped)})
        elif param_key == "gear_weights":
            self.db.upsert_adaptive_params(
                sc,
                gear_weights=dict(clamped) if isinstance(clamped, dict) else {},
                replace_gear_weights=True,
            )
            self.db.set_kv("loadout_reeval_needed", True)
            if self.equipment is not None and hasattr(self.equipment, "build_gear_wishlist"):
                try:
                    self.equipment.build_gear_wishlist()
                except Exception:
                    pass

    def _get_current_param_value(self, scope: str, param_key: str) -> Any:
        row = self.db.get_adaptive_params(scope)
        if param_key == "rest_hp_mult":
            return float(row["rest_hp_mult"]) if row else 1.4
        if param_key == "heal_hp_pct":
            return float(row["heal_hp_pct"]) if row else 0.55
        if param_key == "flee_hp_pct":
            return float(row["flee_hp_pct"]) if row else 0.35
        if param_key == "preferred_style":
            return row.get("preferred_style") if row else None
        if param_key == "pre_buff_required":
            return bool(row["extra"].get("pre_buff_required", False)) if row else False
        if param_key == "ooc_heal_priority":
            return bool(row["extra"].get("ooc_heal_priority", False)) if row else False
        if param_key == "buff_refresh_margin_sec":
            return float(row["extra"].get("buff_refresh_margin_sec", 25.0)) if row else 25.0
        if param_key == "gear_weights":
            if row and row.get("gear_weights"):
                return dict(row["gear_weights"])
            return {}
        return None

    # ------------------------------------------------------------------
    # 1. Experiment Lifecycle (Evaluate Active -> Keep or Revert)
    # ------------------------------------------------------------------
    @staticmethod
    def _is_aggressive_or_efficiency_trial(exp: dict[str, Any]) -> bool:
        pkey = str(exp.get("param_key") or "").strip().lower()
        hyp = str(exp.get("hypothesis") or "").strip().lower()
        if "aggressive" in hyp or "lower_rest" in hyp or "offensive" in hyp or "ooc_heal" in hyp:
            return True
        if pkey == "rest_hp_mult":
            try:
                old_v = float(json.loads(exp["old_value_json"]))
                new_v = float(json.loads(exp["new_value_json"]))
                return new_v < old_v
            except Exception:
                return False
        if pkey == "preferred_style":
            try:
                return str(json.loads(exp["new_value_json"])).lower() == "aggressive"
            except Exception:
                return False
        return False

    @staticmethod
    def _compute_per_encounter_scores(logs: list[dict[str, Any]]) -> tuple[list[float], list[dict[str, Any]]]:
        """Compute clean per-encounter score samples separately from confounded observations."""
        clean_scores: list[float] = []
        confounded: list[dict[str, Any]] = []
        for r in logs:
            if r.get("telemetry_source") == "phase2c" and not r.get("is_clean_damage"):
                confounded.append(r)
                continue
            res_low = str(r.get("result") or "").lower()
            xp = max(0, int(r.get("xp_gained") or 0))
            ttk = max(0.5, float(r.get("time_to_kill_sec") or 1.0))
            xp_min = float(xp) / (ttk / 60.0)
            if res_low == "death":
                clean_scores.append(0.0)
            elif res_low in ("flee", "fled", "recalled"):
                clean_scores.append(round(xp_min * 0.25, 4))
            else:
                clean_scores.append(round(xp_min, 4))
        return clean_scores, confounded

    def _record_strategy_experiment_to_discovery(
        self,
        *,
        exp: dict[str, Any],
        exp_scope: str,
        decision: str,
        old_val: Any,
        new_val: Any,
        baseline_stats: dict[str, Any],
        trial_stats: dict[str, Any],
        confounded_count: int,
        replications: int,
        verified: bool,
    ) -> None:
        """Persist SelfImprover strategy experiments into discovery tables (`mechanic_hypotheses`,
        `experiment_protocols`, `experiment_trials`, and `discovery_facts`)."""
        if not hasattr(self.db, "upsert_mechanic_hypothesis"):
            return
        domain = str(exp["domain"])
        hyp_name = str(exp["hypothesis"])
        param_key = str(exp["param_key"])
        hid = "hyp_si_" + hashlib.sha1(f"{domain}|{exp_scope}|{hyp_name}".encode("utf-8")).hexdigest()[:12]
        pid = "prot_" + hid
        disc_status = "validated" if (decision == "kept" and verified) else ("piloted" if decision == "kept" else "refuted")
        st = self.db.get_character_state()
        char_key = str(st.get("char_name") or "").strip().lower() or None

        self.db.upsert_mechanic_hypothesis(
            hid,
            char_key=char_key,
            entity_type="strategy",
            entity_name=exp_scope,
            field_name=param_key,
            statement=f"{domain}:{hyp_name} ({param_key}: {old_val} -> {new_val})",
            prediction="Treatment increases clean XP/min efficiency without raising deaths or confounds",
            variables={"param_key": param_key, "old_value": old_val, "new_value": new_val},
            controls={"scope": exp_scope, "baseline_n": int(baseline_stats.get("n") or 0)},
            expected_observation="trial_metric > baseline_metric * 1.02 with zero death increase",
            safety_requirements={"max_deaths_delta": 0, "revert_on_regression": True},
            undocumented=False,
            status=disc_status,
            confidence=round(min(0.95, 0.55 + replications * 0.12), 4) if decision == "kept" else 0.25,
            trial_count=int(trial_stats.get("n") or 0) + confounded_count,
            clean_trial_count=int(trial_stats.get("n") or 0),
            confounded_trial_count=confounded_count,
            control_count=int(baseline_stats.get("n") or 0),
            treatment_count=int(trial_stats.get("n") or 0),
            mean_effect=trial_stats.get("mean"),
            variance_effect=trial_stats.get("variance"),
            stddev_effect=trial_stats.get("stddev"),
            uncertainty_bound=(
                round((float(trial_stats["ci_high"]) - float(trial_stats["ci_low"])) / 2.0, 4)
                if trial_stats.get("ci_high") is not None and trial_stats.get("ci_low") is not None
                else None
            ),
            resolution_note=f"decision={decision}, reps={replications}/{self.min_replications}",
        )
        self.db.upsert_experiment_protocol(
            pid,
            hypothesis_id=hid,
            name=f"strategy_ab_{hyp_name}",
            entity_type="strategy",
            entity_name=exp_scope,
            field_name=param_key,
            control_commands=[f"strategy:{param_key}={old_val}"],
            treatment_commands=[f"strategy:{param_key}={new_val}"],
            variables={"param_key": param_key, "old_value": old_val, "new_value": new_val},
            confound_checks=["deaths", "confounded_rounds"],
            safety_bounds={"max_deaths_delta": 0},
            min_clean_trials=max(2, int(exp.get("target_samples") or self.default_target_samples)),
            min_control_trials=1,
        )
        now_u = self._now_utc()
        exp_row_id = exp.get("id") or 0
        if baseline_stats.get("n", 0) > 0 and baseline_stats.get("mean") is not None:
            ctrl_tid = "trl_" + hashlib.sha1(f"{pid}|ctrl|{exp_row_id}|{now_u}".encode("utf-8")).hexdigest()[:14]
            self.db.record_experiment_trial(
                ctrl_tid,
                protocol_id=pid,
                hypothesis_id=hid,
                char_key=char_key or "unknown",
                trial_arm="control",
                command=f"strategy:{param_key}={old_val}",
                pre_state={"param_value": old_val, "stats": baseline_stats},
                post_state={"scope": exp_scope},
                observed_metric=float(baseline_stats["mean"]),
                observed_label=f"control_mean(n={baseline_stats['n']})",
                started_utc=now_u,
                completed_utc=now_u,
                elapsed_sec=0.0,
                confounded=False,
                provenance="live_observation",
            )
        if trial_stats.get("n", 0) > 0 and trial_stats.get("mean") is not None:
            treat_tid = "trl_" + hashlib.sha1(f"{pid}|treat|{exp_row_id}|{now_u}".encode("utf-8")).hexdigest()[:14]
            self.db.record_experiment_trial(
                treat_tid,
                protocol_id=pid,
                hypothesis_id=hid,
                char_key=char_key or "unknown",
                trial_arm="treatment",
                command=f"strategy:{param_key}={new_val}",
                pre_state={"param_value": new_val},
                post_state={"decision": decision, "stats": trial_stats},
                observed_metric=float(trial_stats["mean"]),
                observed_label=f"{decision}(n={trial_stats['n']})",
                started_utc=now_u,
                completed_utc=now_u,
                elapsed_sec=0.0,
                confounded=(confounded_count > int(trial_stats["n"])),
                confound_reasons=(["high_confound_ratio"] if confounded_count > int(trial_stats["n"]) else []),
                provenance="live_observation",
            )
        if decision == "kept" and verified and hasattr(self.db, "upsert_discovery_fact"):
            fid = "fct_si_" + hashlib.sha1(f"{exp_scope}|{param_key}|{hyp_name}".encode("utf-8")).hexdigest()[:12]
            self.db.upsert_discovery_fact(
                fid,
                entity_type="strategy",
                entity_name=exp_scope,
                field_name=param_key,
                fact_value=new_val,
                summary=f"Verified {param_key}={new_val} on scope={exp_scope} (reps={replications}, mean={trial_stats.get('mean')}, std={trial_stats.get('stddev')})",
                context_key=exp_scope,
                status="validated",
                provenance="empirical_validated",
                confidence=round(min(0.95, 0.60 + replications * 0.12), 4),
                sample_count=int(trial_stats.get("n") or 0) + confounded_count,
                clean_sample_count=int(trial_stats.get("n") or 0),
                mean_val=trial_stats.get("mean"),
                variance_val=trial_stats.get("variance"),
                stddev_val=trial_stats.get("stddev"),
                uncertainty_low=trial_stats.get("ci_low"),
                uncertainty_high=trial_stats.get("ci_high"),
                supporting_hypothesis_id=hid,
            )

    def _evaluate_active_experiments(self, scope: str = "global") -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        active_rows = self.db.get_strategy_experiments(status="active", limit=50)
        st = self.db.get_character_state()
        hp_max = int(st.get("hp_max") or 0) or None
        scope_low = scope.strip().lower()

        for exp in active_rows:
            exp_scope = str(exp["scope"]).strip().lower()
            if scope_low != "global" and exp_scope != scope_low:
                continue
            exp_id = int(exp["id"])
            domain = str(exp["domain"])
            param_key = str(exp["param_key"])
            hyp = str(exp["hypothesis"])

            ad_row = self.db.get_adaptive_params(exp_scope)
            cursors = (ad_row["extra"].get("active_exp_cursors") if ad_row else None) or {}
            cursor = cursors.get(str(exp_id))

            base_logs: list[dict[str, Any]] = []
            if isinstance(cursor, dict) and ("mob_encounter_id" in cursor or "combat_log_id" in cursor):
                cursor_src = str(cursor.get("telemetry_source") or "auto").lower()
                if cursor_src == "phase2c":
                    all_scope_logs = self._query_combat_logs(scope=exp_scope, source_mode="phase2c")
                    enc_cut = int(cursor.get("mob_encounter_id") or 0)
                    base_logs = [r for r in all_scope_logs if int(r["id"]) <= enc_cut][-15:]
                    trial_logs = [r for r in all_scope_logs if int(r["id"]) > enc_cut]
                else:
                    enc_cut = int(cursor.get("mob_encounter_id") or 0)
                    cl_cut = int(cursor.get("combat_log_id") or 0)
                    p2c_all = self._query_combat_logs(scope=exp_scope, source_mode="phase2c")
                    p2c_trial = [r for r in p2c_all if int(r["id"]) > enc_cut]
                    if p2c_trial:
                        base_logs = [r for r in p2c_all if int(r["id"]) <= enc_cut][-15:]
                        trial_logs = p2c_trial
                    else:
                        leg_all = self._query_combat_logs(scope=exp_scope, source_mode="legacy")
                        base_logs = [r for r in leg_all if int(r["id"]) <= cl_cut][-15:]
                        trial_logs = [r for r in leg_all if int(r["id"]) > cl_cut]
                trial_rest_sec = self._query_rest_duration(
                    after_id=int(cursor.get("perf_id") or 0)
                )
                base_deaths = int(cursor.get("baseline_deaths") or 0)
                base_n = max(1, int(exp.get("baseline_samples") or 1))
                base_death_rate = float(base_deaths) / float(base_n)
            else:
                all_logs = self._query_combat_logs(scope=exp_scope)
                base_n = int(exp.get("baseline_samples") or 0)
                trial_logs = all_logs[base_n:] if base_n < len(all_logs) else []
                trial_rest_sec = 0.0
                base_logs = all_logs[:base_n]
                base_deaths = sum(
                    1 for r in base_logs if str(r.get("result") or "").lower() == "death"
                )
                base_death_rate = (
                    float(base_deaths) / float(len(base_logs)) if base_logs else 0.0
                )

            trial_n = len(trial_logs)
            if trial_n == 0:
                continue

            metrics = self._compute_window_metrics(
                trial_logs, rest_sec=trial_rest_sec, hp_max=hp_max
            )
            base_scores, _ = self._compute_per_encounter_scores(base_logs)
            trial_scores, conf_trials = self._compute_per_encounter_scores(trial_logs)
            baseline_stats = compute_sample_stats(base_scores)
            trial_stats = compute_sample_stats(trial_scores)
            stat_eval = evaluate_controlled_hypothesis(
                base_scores,
                trial_scores,
                direction="increase",
                min_trials=max(1, int(exp.get("target_samples") or self.default_target_samples)),
                min_controls=0,
            )

            trial_deaths = int(metrics["deaths"])
            trial_score = float(metrics["score"])
            baseline_metric = float(exp.get("baseline_metric") or 0.0)
            target_samples = max(1, int(exp.get("target_samples") or self.default_target_samples))

            # Fail fast on deaths during aggressive/efficiency trials, any death spike,
            # or majority confounded trials showing severe regression
            fail_fast_death = trial_deaths > 0 and (
                base_death_rate == 0.0
                or self._is_aggressive_or_efficiency_trial(exp)
                or metrics["death_rate"] > base_death_rate
            )
            confound_ratio = float(len(conf_trials)) / float(max(1, trial_n))
            confounded_degradation = bool(
                confound_ratio > 0.50 and baseline_metric > 0 and trial_score < baseline_metric
            )

            if not fail_fast_death and not confounded_degradation and trial_n < target_samples:
                self.db.update_strategy_experiment(
                    exp_id, trial_metric=trial_score, trial_samples=trial_n
                )
                results.append(
                    {
                        "experiment_id": exp_id,
                        "domain": domain,
                        "scope": exp_scope,
                        "hypothesis": hyp,
                        "decision": "in_progress",
                        "trial_samples": trial_n,
                        "target_samples": target_samples,
                        "trial_metric": trial_score,
                        "trial_stats": trial_stats,
                        "baseline_stats": baseline_stats,
                    }
                )
                continue

            improved = (
                not fail_fast_death
                and not confounded_degradation
                and metrics["death_rate"] <= base_death_rate
                and trial_score > (baseline_metric * 1.02 if baseline_metric > 0 else 0.0)
            )
            now_iso = utc_now_iso()
            old_val = json.loads(exp["old_value_json"])
            new_val = json.loads(exp["new_value_json"])

            if improved:
                self.db.update_strategy_experiment(
                    exp_id,
                    trial_metric=trial_score,
                    trial_samples=trial_n,
                    status="kept",
                    evaluated_at=now_iso,
                )
                existing_lesson = self.db.get_process_lesson_by_key(
                    f"exp:{domain}:{hyp}:{exp_scope}"
                )
                prev_conf = (
                    float(existing_lesson["confidence"]) if existing_lesson else 0.60
                )
                self.db.upsert_process_lesson(
                    domain=domain,
                    scope=exp_scope,
                    lesson_key=f"exp:{domain}:{hyp}:{exp_scope}",
                    trigger_condition=f"self_improver:{domain}:{hyp}",
                    action={param_key: new_val, "hypothesis": hyp},
                    confidence=min(0.95, prev_conf + 0.12),
                    wins_delta=1,
                    evidence={
                        "experiment_id": exp_id,
                        "baseline_metric": baseline_metric,
                        "trial_metric": trial_score,
                        "trial_samples": trial_n,
                        "baseline_stats": baseline_stats,
                        "trial_stats": trial_stats,
                        "stat_status": stat_eval.get("status"),
                    },
                    active=True,
                )
                decision = "kept"
            else:
                self.db.update_strategy_experiment(
                    exp_id,
                    trial_metric=trial_score,
                    trial_samples=trial_n,
                    status="reverted",
                    evaluated_at=now_iso,
                )
                self._apply_param_change(
                    exp_scope, param_key, old_val, sync_tactical_override=True
                )
                self._set_cooldown(domain, exp_scope, hyp)
                existing_lesson = self.db.get_process_lesson_by_key(
                    f"exp:{domain}:{hyp}:{exp_scope}"
                )
                prev_conf = (
                    float(existing_lesson["confidence"]) if existing_lesson else 0.50
                )
                self.db.upsert_process_lesson(
                    domain=domain,
                    scope=exp_scope,
                    lesson_key=f"exp:{domain}:{hyp}:{exp_scope}",
                    trigger_condition=f"self_improver:{domain}:{hyp}",
                    action={"reverted_to": old_val, "rejected_hypothesis": hyp},
                    confidence=max(0.10, prev_conf - 0.15),
                    regressions_delta=1,
                    evidence={
                        "experiment_id": exp_id,
                        "baseline_metric": baseline_metric,
                        "trial_metric": trial_score,
                        "trial_deaths": trial_deaths,
                        "fail_fast": fail_fast_death,
                        "confounded_degradation": confounded_degradation,
                        "baseline_stats": baseline_stats,
                        "trial_stats": trial_stats,
                    },
                    active=True,
                )
                decision = "reverted"

            rep_info = self._record_experiment_replication(
                domain=domain,
                scope=exp_scope,
                hypothesis=hyp,
                param_key=param_key,
                old_value=old_val,
                new_value=new_val,
                kept=(decision == "kept"),
                baseline_metric=baseline_metric,
                trial_metric=trial_score,
                trial_samples=trial_n,
            )
            self._record_strategy_experiment_to_discovery(
                exp=exp,
                exp_scope=exp_scope,
                decision=decision,
                old_val=old_val,
                new_val=new_val,
                baseline_stats=baseline_stats,
                trial_stats=trial_stats,
                confounded_count=len(conf_trials),
                replications=int(rep_info["replications"]),
                verified=bool(rep_info["verified"]),
            )

            # Clean up cursor entry for completed experiment
            if ad_row and str(exp_id) in cursors:
                new_cursors = {k: v for k, v in cursors.items() if k != str(exp_id)}
                self.db.upsert_adaptive_params(
                    exp_scope, extra={"active_exp_cursors": new_cursors}
                )

            results.append(
                {
                    "experiment_id": exp_id,
                    "domain": domain,
                    "scope": exp_scope,
                    "hypothesis": hyp,
                    "decision": decision,
                    "baseline_metric": baseline_metric,
                    "trial_metric": trial_score,
                    "trial_samples": trial_n,
                    "trial_deaths": trial_deaths,
                    "confounded_samples": len(conf_trials),
                    "baseline_stats": baseline_stats,
                    "trial_stats": trial_stats,
                    "replications": rep_info["replications"],
                    "min_replications": rep_info["min_replications"],
                    "verified_conclusion": rep_info["verified"],
                }
            )
        return results

    def _record_experiment_replication(
        self,
        *,
        domain: str,
        scope: str,
        hypothesis: str,
        param_key: str,
        old_value: Any,
        new_value: Any,
        kept: bool,
        baseline_metric: float,
        trial_metric: float,
        trial_samples: int,
    ) -> dict[str, Any]:
        ledger = self.db.get_kv("self_improver_replications", {})
        if not isinstance(ledger, dict):
            ledger = {}
        key = self._cooldown_key(domain, scope, hypothesis)
        entry = dict(ledger.get(key) or {})
        reps = int(entry.get("replications") or 0)
        refs = int(entry.get("refutations") or 0)
        if kept:
            reps += 1
        else:
            refs += 1
        verified = bool(kept and reps >= self.min_replications)
        entry.update(
            {
                "domain": domain,
                "scope": scope,
                "hypothesis": hypothesis,
                "param_key": param_key,
                "last_new_value": new_value,
                "replications": reps,
                "refutations": refs,
                "min_replications": self.min_replications,
                "verified": verified,
                "last_outcome": "kept" if kept else "reverted",
                "updated_at_utc": self._now_utc(),
            }
        )
        ledger[key] = entry
        self.db.set_kv("self_improver_replications", ledger)

        if self.knowledge is not None and hasattr(self.knowledge, "record_experiment_finding"):
            try:
                self.knowledge.record_experiment_finding(
                    domain=domain,
                    scope=scope,
                    hypothesis=hypothesis,
                    param_key=param_key,
                    old_value=old_value,
                    new_value=new_value,
                    kept=kept,
                    baseline_metric=baseline_metric,
                    trial_metric=trial_metric,
                    trial_samples=trial_samples,
                    replications=reps,
                    min_replications=self.min_replications,
                    observed_at_utc=self._now_utc(),
                )
            except Exception:
                pass
        return entry

    def get_replication_status(self, domain: str, scope: str, hypothesis: str) -> dict[str, Any]:
        ledger = self.db.get_kv("self_improver_replications", {})
        if not isinstance(ledger, dict):
            return {"replications": 0, "refutations": 0, "min_replications": self.min_replications, "verified": False}
        key = self._cooldown_key(domain, scope, hypothesis)
        entry = ledger.get(key)
        if isinstance(entry, dict):
            return dict(entry)
        return {"replications": 0, "refutations": 0, "min_replications": self.min_replications, "verified": False}

    def can_run_safe_experiment(
        self,
        *,
        logs: Optional[list[dict[str, Any]]] = None,
        window: Optional[dict[str, Any]] = None,
        hp_max: Optional[int] = None,
        player_state: Optional[dict[str, Any]] = None,
    ) -> tuple[bool, str]:
        """Safety gate verifying non-combat, high HP, and zero recent deaths/flees before experimentation."""
        st = player_state if player_state is not None else self.db.get_character_state()
        if st.get("in_combat"):
            return False, "in_combat"
        eff_hp_max = hp_max if hp_max is not None else (int(st.get("hp_max") or 0) or None)
        hp_cur = st.get("hp_cur")
        if eff_hp_max is None or eff_hp_max <= 0 or hp_cur is None:
            return False, "vitals_unknown"
        if float(hp_cur) < float(eff_hp_max) * 0.85:
            return False, f"low_hp:{hp_cur}/{eff_hp_max}"
        if window is not None:
            if int(window.get("deaths") or 0) > 0:
                return False, "recent_deaths_in_window"
            if int(window.get("flees") or 0) > 0:
                return False, "recent_flees_in_window"
        if logs is not None and len(logs) < 6:
            return False, f"insufficient_baseline_samples:{len(logs)}"
        return True, "safe"

    def _start_experiment(
        self,
        *,
        domain: str,
        scope: str,
        hypothesis: str,
        param_key: str,
        old_value: Any,
        new_value: Any,
        baseline_metric: float,
        baseline_samples: int,
        baseline_deaths: int,
        target_samples: Optional[int] = None,
    ) -> Optional[dict[str, Any]]:
        sc = scope.strip().lower()
        if self.db.get_active_experiment(domain, sc) is not None:
            return None
        if self._is_on_cooldown(domain, sc, hypothesis):
            return None

        max_enc_id = self._max_table_id("mob_encounters")
        max_cl_id = self._max_table_id("combat_logs")
        max_perf_id = self._max_table_id("perf_metrics")
        max_run_id = self._max_table_id("runs")
        has_p2c = bool(self._query_combat_logs(scope=sc, limit=1, source_mode="phase2c"))

        exp_id = self.db.insert_strategy_experiment(
            domain=domain,
            scope=sc,
            hypothesis=hypothesis,
            param_key=param_key,
            old_value=old_value,
            new_value=new_value,
            baseline_metric=baseline_metric,
            baseline_samples=baseline_samples,
            target_samples=target_samples or self.default_target_samples,
        )
        ad_row = self.db.get_adaptive_params(sc)
        cursors = dict((ad_row["extra"].get("active_exp_cursors") if ad_row else None) or {})
        cursors[str(exp_id)] = {
            "mob_encounter_id": max_enc_id,
            "combat_log_id": max_cl_id,
            "telemetry_source": "phase2c" if has_p2c else "auto",
            "perf_id": max_perf_id,
            "run_id": max_run_id,
            "baseline_deaths": int(baseline_deaths),
        }
        self.db.upsert_adaptive_params(sc, extra={"active_exp_cursors": cursors})
        self._apply_param_change(sc, param_key, new_value, sync_tactical_override=True)
        return {
            "experiment_id": exp_id,
            "domain": domain,
            "scope": sc,
            "hypothesis": hypothesis,
            "param_key": param_key,
            "old_value": old_value,
            "new_value": new_value,
            "baseline_metric": baseline_metric,
            "baseline_samples": baseline_samples,
        }

    # ------------------------------------------------------------------
    # 2. Hypothesis Formation (Combat/Survival & Gear Weights)
    # ------------------------------------------------------------------
    def _maybe_propose_combat_survival(
        self,
        *,
        scope: str,
        logs: list[dict[str, Any]],
        window: dict[str, Any],
        hp_max: Optional[int],
    ) -> Optional[dict[str, Any]]:
        sc = scope.strip().lower()
        if self.db.get_active_experiment("combat_survival", sc) is not None:
            return None
        if not logs:
            return None

        deaths = int(window["deaths"])
        flees = int(window["flees"])
        cur_flee = float(self._get_current_param_value(sc, "flee_hp_pct"))
        cur_heal = float(self._get_current_param_value(sc, "heal_hp_pct"))
        cur_rest = float(self._get_current_param_value(sc, "rest_hp_mult"))
        cur_style = self._get_current_param_value(sc, "preferred_style")
        cur_pre_buff = bool(self._get_current_param_value(sc, "pre_buff_required"))
        cur_ooc_heal = bool(self._get_current_param_value(sc, "ooc_heal_priority"))

        hp_dipped_near_flee = False
        if hp_max and hp_max > 0:
            for r in logs:
                if r.get("telemetry_source") == "phase2c" and not r.get("is_clean_damage"):
                    continue
                if r.get("damage_taken") is None:
                    continue
                dmg = max(0, int(r["damage_taken"]))
                if (float(hp_max - dmg) / float(hp_max)) < (cur_flee + 0.10):
                    hp_dipped_near_flee = True
                    break

        sinks = self.db.get_top_time_sinks(limit=3)
        top_sink = str(sinks[0]["metric_type"]).lower() if sinks else None

        # Travel sink check -> write verified process lesson
        if top_sink == "travel" and float(sinks[0].get("total_sec") or 0.0) > 0:
            st = self.db.get_character_state()
            cls = st.get("class_name")
            lvl = int(st.get("level") or 1)
            has_word_recall = bool(
                cls
                and self.db.character_has_usable_skill(
                    cls, "word of recall", lvl, char_name=st.get("char_name")
                )
            )
            has_recall_book = bool(self.db.get_kv("book_of_the_lands_verified"))
            self.db.upsert_process_lesson(
                domain="navigation_efficiency",
                scope=sc,
                lesson_key=f"travel_sink_local_loops_or_recall:{sc}",
                trigger_condition="perf_metrics top sink is travel",
                action={
                    "prefer_longer_local_loops": True,
                    "word_of_recall_unlocked": has_word_recall,
                    "recall_book_verified": has_recall_book,
                },
                confidence=0.75,
                evidence={"travel_total_sec": sinks[0].get("total_sec")},
                active=True,
            )

        base_m = float(window["score"])
        base_n = len(logs)

        # Survival drop -> defensive hypothesis (one change at a time)
        if deaths > 0 or flees >= 2 or hp_dipped_near_flee:
            if cur_heal < 0.80 and not self._is_on_cooldown(
                "combat_survival", sc, "raise_heal_hp_pct"
            ):
                new_heal = round(min(0.85, cur_heal + 0.10), 4)
                if new_heal > cur_heal:
                    return self._start_experiment(
                        domain="combat_survival",
                        scope=sc,
                        hypothesis="raise_heal_hp_pct",
                        param_key="heal_hp_pct",
                        old_value=cur_heal,
                        new_value=new_heal,
                        baseline_metric=base_m,
                        baseline_samples=base_n,
                        baseline_deaths=deaths,
                    )

            if cur_rest < 2.0 and not self._is_on_cooldown(
                "combat_survival", sc, "raise_rest_hp_mult"
            ):
                new_rest = round(min(2.20, cur_rest + 0.25), 4)
                if new_rest > cur_rest:
                    return self._start_experiment(
                        domain="combat_survival",
                        scope=sc,
                        hypothesis="raise_rest_hp_mult",
                        param_key="rest_hp_mult",
                        old_value=cur_rest,
                        new_value=new_rest,
                        baseline_metric=base_m,
                        baseline_samples=base_n,
                        baseline_deaths=deaths,
                    )

            verified_styles = self._get_verified_styles()
            safer_style = next(
                (s for s in ("evasive", "defensive") if s in verified_styles), None
            )
            if (
                safer_style
                and safer_style != (cur_style or "").lower()
                and not self._is_on_cooldown("combat_survival", sc, "safer_combat_style")
            ):
                return self._start_experiment(
                    domain="combat_survival",
                    scope=sc,
                    hypothesis="safer_combat_style",
                    param_key="preferred_style",
                    old_value=cur_style,
                    new_value=safer_style,
                    baseline_metric=base_m,
                    baseline_samples=base_n,
                    baseline_deaths=deaths,
                )

            if (
                not cur_pre_buff
                and self._has_verified_pre_buff()
                and not self._is_on_cooldown("combat_survival", sc, "enable_pre_buff")
            ):
                return self._start_experiment(
                    domain="combat_survival",
                    scope=sc,
                    hypothesis="enable_pre_buff",
                    param_key="pre_buff_required",
                    old_value=cur_pre_buff,
                    new_value=True,
                    baseline_metric=base_m,
                    baseline_samples=base_n,
                    baseline_deaths=deaths,
                )
            return None

        # Comfortable survival + rest sink (or low damage margin) -> efficiency trial
        comfortable = base_n >= 10 and window["survival_rate"] >= 0.98 and flees == 0
        rest_sink = top_sink == "rest"
        clean_dmg_samples = int(window.get("clean_damage_samples") or 0)
        low_dmg_margin = bool(
            clean_dmg_samples > 0
            and hp_max
            and hp_max > 0
            and float(window["avg_dmg"]) <= float(hp_max) * 0.25
        )
        if comfortable and (rest_sink or low_dmg_margin):
            if (
                rest_sink
                and not cur_ooc_heal
                and self._has_verified_ooc_heal_spell()
                and not self._is_on_cooldown("combat_survival", sc, "prioritize_ooc_heal")
            ):
                return self._start_experiment(
                    domain="combat_survival",
                    scope=sc,
                    hypothesis="prioritize_ooc_heal",
                    param_key="ooc_heal_priority",
                    old_value=False,
                    new_value=True,
                    baseline_metric=base_m,
                    baseline_samples=base_n,
                    baseline_deaths=deaths,
                )

            if cur_rest > 1.15 and not self._is_on_cooldown(
                "combat_survival", sc, "lower_rest_hp_mult"
            ):
                new_rest = round(max(1.10, cur_rest - 0.15), 4)
                if new_rest < cur_rest:
                    return self._start_experiment(
                        domain="combat_survival",
                        scope=sc,
                        hypothesis="lower_rest_hp_mult",
                        param_key="rest_hp_mult",
                        old_value=cur_rest,
                        new_value=new_rest,
                        baseline_metric=base_m,
                        baseline_samples=base_n,
                        baseline_deaths=deaths,
                    )

            verified_styles = self._get_verified_styles()
            if (
                "aggressive" in verified_styles
                and (cur_style or "").lower() != "aggressive"
                and not self._is_on_cooldown(
                    "combat_survival", sc, "try_aggressive_style"
                )
            ):
                return self._start_experiment(
                    domain="combat_survival",
                    scope=sc,
                    hypothesis="try_aggressive_style",
                    param_key="preferred_style",
                    old_value=cur_style,
                    new_value="aggressive",
                    baseline_metric=base_m,
                    baseline_samples=base_n,
                    baseline_deaths=deaths,
                )

            cur_buf_margin = float(self._get_current_param_value(sc, "buff_refresh_margin_sec") or 25.0)
            if (
                self._has_verified_pre_buff()
                and cur_buf_margin > 15.0
                and not self._is_on_cooldown("combat_survival", sc, "tighten_buff_refresh_margin")
            ):
                new_margin = round(max(12.0, cur_buf_margin - 8.0), 4)
                return self._start_experiment(
                    domain="combat_survival",
                    scope=sc,
                    hypothesis="tighten_buff_refresh_margin",
                    param_key="buff_refresh_margin_sec",
                    old_value=cur_buf_margin,
                    new_value=new_margin,
                    baseline_metric=base_m,
                    baseline_samples=base_n,
                    baseline_deaths=deaths,
                )

        return None

    def _maybe_propose_gear_weights(
        self,
        *,
        scope: str,
        logs: list[dict[str, Any]],
        window: dict[str, Any],
        hp_max: Optional[int],
    ) -> Optional[dict[str, Any]]:
        sc = scope.strip().lower()
        if self.db.get_active_experiment("gear_weights", sc) is not None:
            return None
        if not logs:
            return None

        st = self.db.get_character_state()
        cls = (st.get("class_name") or "warrior").strip().lower()
        lvl = int(st.get("level") or 1)
        base_weights = get_class_stat_weights(cls, lvl)
        cur_overrides = self._get_current_param_value(sc, "gear_weights")
        eff_weights = {**base_weights, **(cur_overrides if isinstance(cur_overrides, dict) else {})}

        deaths = int(window["deaths"])
        flees = int(window["flees"])
        max_dmg = int(window["max_dmg"])
        avg_dmg = float(window["avg_dmg"])
        avg_ttk = float(window["avg_ttk"])
        clean_dmg_samples = int(window.get("clean_damage_samples") or 0)

        heavy_burst = deaths > 0 or (
            clean_dmg_samples > 0
            and hp_max is not None
            and hp_max > 0
            and (max_dmg >= int(hp_max * 0.45) or avg_dmg >= float(hp_max) * 0.30)
        )

        if heavy_burst and not self._is_on_cooldown(
            "gear_weights", sc, "shift_gear_weights_defensive"
        ):
            new_weights = dict(eff_weights)
            new_weights["ac"] = round(max(eff_weights["ac"] * 2.2, eff_weights["ac"] + 3.0), 3)
            new_weights["hp"] = round(max(eff_weights["hp"] * 2.5, eff_weights["hp"] + 2.0), 3)
            new_weights["constitution"] = round(
                max(eff_weights["constitution"] * 1.6, eff_weights["constitution"] + 2.0), 3
            )
            new_weights["damroll"] = round(max(0.5, eff_weights["damroll"] * 0.70), 3)
            new_weights["hitroll"] = round(max(0.5, eff_weights["hitroll"] * 0.80), 3)
            return self._start_experiment(
                domain="gear_weights",
                scope=sc,
                hypothesis="shift_gear_weights_defensive",
                param_key="gear_weights",
                old_value=cur_overrides if isinstance(cur_overrides, dict) else {},
                new_value=new_weights,
                baseline_metric=float(window["score"]),
                baseline_samples=len(logs),
                baseline_deaths=deaths,
            )

        low_burst = (
            hp_max is None
            or hp_max <= 0
            or (clean_dmg_samples > 0 and max_dmg < int(hp_max * 0.35))
        )
        slow_ttk = avg_ttk >= 12.0
        if (
            len(logs) >= 6
            and deaths == 0
            and flees == 0
            and low_burst
            and slow_ttk
            and not self._is_on_cooldown(
                "gear_weights", sc, "shift_gear_weights_offensive"
            )
        ):
            new_weights = dict(eff_weights)
            new_weights["damroll"] = round(max(eff_weights["damroll"] * 1.40, eff_weights["damroll"] + 2.0), 3)
            new_weights["hitroll"] = round(max(eff_weights["hitroll"] * 1.30, eff_weights["hitroll"] + 1.5), 3)
            new_weights["weapon_avg"] = round(max(eff_weights["weapon_avg"] * 1.35, eff_weights["weapon_avg"] + 1.5), 3)
            if cls in CASTER_CLASSES:
                new_weights["intelligence"] = round(eff_weights["intelligence"] * 1.35, 3)
                new_weights["wisdom"] = round(eff_weights["wisdom"] * 1.35, 3)
            return self._start_experiment(
                domain="gear_weights",
                scope=sc,
                hypothesis="shift_gear_weights_offensive",
                param_key="gear_weights",
                old_value=cur_overrides if isinstance(cur_overrides, dict) else {},
                new_value=new_weights,
                baseline_metric=float(window["score"]),
                baseline_samples=len(logs),
                baseline_deaths=deaths,
            )

        return None

    def _maybe_propose_knowledge_claim_experiment(
        self,
        *,
        scope: str,
        logs: list[dict[str, Any]],
        window: dict[str, Any],
        hp_max: Optional[int],
    ) -> Optional[dict[str, Any]]:
        """Propose bounded, reversible controlled trials on uncertain knowledge claims only when safe."""
        sc = scope.strip().lower()
        if self.db.get_active_experiment("knowledge_hypothesis", sc) is not None:
            return None
        safe_ok, _ = self.can_run_safe_experiment(logs=logs, window=window, hp_max=hp_max)
        if not safe_ok:
            return None

        if self.knowledge is not None and hasattr(self.knowledge, "query_claims"):
            claims = self.knowledge.query_claims(include_inactive=False, include_evidence=False, limit=120)
        else:
            claims = []
        unsafe_words = ("death", "ankheg", "boss", "fatal", "suicide", "kill blacksmith", "roaming")
        for c in claims:
            st_ver = str(c.get("verification_status") or "")
            if st_ver not in ("unverified", "ambiguous", "partially_supported"):
                continue
            src = str(c.get("source_type") or "")
            if src not in ("help", "player", "experimental"):
                continue
            dom = str(c.get("domain") or "").lower()
            if dom not in ("spell", "combat_mechanic", "combat_survival", "consumable", "player_tip"):
                continue
            txt = f"{c.get('subject') or ''} {c.get('claim_summary') or ''}".lower()
            if any(w in txt for w in unsafe_words):
                continue

            # Map safe reversible claim topics to concrete bounded tunable parameters
            if any(k in txt for k in ("cure light", "cure serious", "heal", "restoration")):
                if self._has_verified_ooc_heal_spell():
                    hyp = "verify_ooc_heal_claim"
                    rep = self.get_replication_status("knowledge_hypothesis", sc, hyp)
                    if rep.get("verified") or self._is_on_cooldown("knowledge_hypothesis", sc, hyp):
                        continue
                    cur_val = bool(self._get_current_param_value(sc, "ooc_heal_priority"))
                    return self._start_experiment(
                        domain="knowledge_hypothesis",
                        scope=sc,
                        hypothesis=hyp,
                        param_key="ooc_heal_priority",
                        old_value=cur_val,
                        new_value=(not cur_val) if cur_val is False else True,
                        baseline_metric=float(window["score"]),
                        baseline_samples=len(logs),
                        baseline_deaths=int(window["deaths"]),
                    )
            if any(k in txt for k in ("sanctuary", "armor", "bless", "buff")):
                if self._has_verified_pre_buff():
                    hyp = "verify_pre_buff_claim"
                    rep = self.get_replication_status("knowledge_hypothesis", sc, hyp)
                    if rep.get("verified") or self._is_on_cooldown("knowledge_hypothesis", sc, hyp):
                        continue
                    cur_val = bool(self._get_current_param_value(sc, "pre_buff_required"))
                    return self._start_experiment(
                        domain="knowledge_hypothesis",
                        scope=sc,
                        hypothesis=hyp,
                        param_key="pre_buff_required",
                        old_value=cur_val,
                        new_value=True,
                        baseline_metric=float(window["score"]),
                        baseline_samples=len(logs),
                        baseline_deaths=int(window["deaths"]),
                    )

        # Also inspect untested help_claims from discovery tables for safe parameter experiments
        if hasattr(self.db, "query_help_claims"):
            for hc in self.db.query_help_claims(verification_status="untested", limit=50):
                h_txt = f"{hc.get('entity_name') or ''} {hc.get('claim_text') or ''}".lower()
                if any(w in h_txt for w in unsafe_words):
                    continue
                if any(k in h_txt for k in ("duration", "lasts", "armor", "sanctuary", "bless", "shield")):
                    if self._has_verified_pre_buff():
                        hyp = "verify_help_claim_pre_buff"
                        rep = self.get_replication_status("knowledge_hypothesis", sc, hyp)
                        if rep.get("verified") or self._is_on_cooldown("knowledge_hypothesis", sc, hyp):
                            continue
                        cur_val = bool(self._get_current_param_value(sc, "pre_buff_required"))
                        return self._start_experiment(
                            domain="knowledge_hypothesis",
                            scope=sc,
                            hypothesis=hyp,
                            param_key="pre_buff_required",
                            old_value=cur_val,
                            new_value=(not cur_val) if cur_val is False else True,
                            baseline_metric=float(window["score"]),
                            baseline_samples=len(logs),
                            baseline_deaths=int(window["deaths"]),
                        )
        return None

    # ------------------------------------------------------------------
    # 3. Main Closed-Loop Entrypoint: review_and_refine()
    # ------------------------------------------------------------------
    def review_and_refine(
        self,
        *,
        scope: str = "global",
        current_area: Optional[str] = None,
        target_mob: Optional[str] = None,
    ) -> dict[str, Any]:
        """Observe recent runs/combats/sinks, evaluate active trials, and start bounded new trials."""
        requested_scope = scope.strip().lower() if scope else "global"
        sc = self.db.get_character_class_scope_key(requested_scope)
        if not sc:
            return {
                "scope": requested_scope,
                "storage_scope": None,
                "window": self._compute_window_metrics([], rest_sec=0.0),
                "evaluated": [],
                "started": [],
                "active_experiments": [],
                "reason": "active_character_class_required",
            }

        evaluated = self._evaluate_active_experiments(scope=sc)

        recent_logs = self._query_combat_logs(scope=sc, limit=15, newest_first=True)
        st = self.db.get_character_state()
        hp_max = int(st.get("hp_max") or 0) or None

        # Compute baseline rest_sec matching recent_logs window
        max_perf = self._max_table_id("perf_metrics")
        rest_sec = self._query_rest_duration(before_or_eq_id=max_perf, limit_rows=20)
        window = self._compute_window_metrics(
            recent_logs, rest_sec=rest_sec, hp_max=hp_max
        )

        started: list[dict[str, Any]] = []
        exp_cs = self._maybe_propose_combat_survival(
            scope=sc, logs=recent_logs, window=window, hp_max=hp_max
        )
        if exp_cs is not None:
            started.append(exp_cs)

        exp_gw = self._maybe_propose_gear_weights(
            scope=sc, logs=recent_logs, window=window, hp_max=hp_max
        )
        if exp_gw is not None:
            started.append(exp_gw)

        if not started:
            exp_kh = self._maybe_propose_knowledge_claim_experiment(
                scope=sc, logs=recent_logs, window=window, hp_max=hp_max
            )
            if exp_kh is not None:
                started.append(exp_kh)

        return {
            "scope": requested_scope,
            "storage_scope": sc,
            "window": window,
            "evaluated": evaluated,
            "started": started,
            "active_experiments": [
                exp for exp in self.db.get_strategy_experiments(status="active")
                if str(exp.get("scope") or "").strip().lower() == sc
            ],
        }

    # ------------------------------------------------------------------
    # 4. Blocked Goal Re-Evaluation: recheck_blocked_goals()
    # ------------------------------------------------------------------
    def _classify_text_against_db_patterns(self, text: str) -> dict[str, Any]:
        if self.quests is not None and hasattr(self.quests, "classify_and_extract_quest"):
            return self.quests.classify_and_extract_quest(text)
        clean = str(text or "").strip()
        patterns = self.db.get_quest_patterns(include_unverified=False)
        for pat in patterns:
            try:
                rx = re.compile(pat["pattern_regex"], re.IGNORECASE)
            except re.error:
                continue
            m = rx.search(clean)
            if not m:
                continue
            groups_map = json.loads(pat.get("entity_groups_json") or "{}")
            entities: dict[str, Any] = {
                "mob": None,
                "item": None,
                "npc": None,
                "area": None,
                "room": None,
                "count": 1,
                "phrase": None,
            }
            for ek, gref in groups_map.items():
                try:
                    val = m.group(gref)
                except IndexError:
                    val = None
                if val:
                    if ek == "count":
                        try:
                            entities["count"] = max(1, int(val))
                        except ValueError:
                            pass
                    else:
                        entities[ek if ek != "npc2" else "npc"] = str(val).strip().strip(".,;'\"")
            return {
                "quest_type": pat["quest_type"],
                "pattern_id": pat["id"],
                "entities": entities,
                "needs_review": False,
            }
        return {"quest_type": "other", "pattern_id": None, "entities": {}, "needs_review": True}

    def _resolve_quest_targets_fallback(self, quest: dict[str, Any]) -> dict[str, Any]:
        if self.quests is not None and hasattr(self.quests, "resolve_quest_targets"):
            return self.quests.resolve_quest_targets(quest)
        try:
            req = json.loads(quest.get("requirements_json") or "{}")
            if not isinstance(req, dict):
                req = {}
        except Exception:
            req = {}
        t_mob = quest.get("target_mob") or req.get("target_mob")
        t_area = quest.get("target_area") or req.get("target_area")
        t_item = quest.get("target_item") or req.get("target_item")
        t_npc = req.get("target_npc")
        t_room = req.get("target_room")

        spawn_rooms: list[dict[str, Any]] = []
        if t_mob:
            spawn_rooms = [
                dict(r)
                for r in self.db.conn.execute(
                    "SELECT * FROM mob_spawns WHERE LOWER(mob_name) LIKE ? ORDER BY seen_count DESC",
                    (f"%{str(t_mob).lower()}%",),
                ).fetchall()
            ]
        npc_rooms: list[dict[str, Any]] = []
        if t_npc:
            for r in self.db.conn.execute(
                "SELECT room_key FROM mob_spawns WHERE LOWER(mob_name) LIKE ?",
                (f"%{str(t_npc).lower()}%",),
            ).fetchall():
                rm = self.db.get_room(r["room_key"])
                if rm:
                    npc_rooms.append(rm)
        target_rooms: list[dict[str, Any]] = []
        if t_room:
            target_rooms = [
                dict(r)
                for r in self.db.conn.execute(
                    "SELECT * FROM rooms WHERE LOWER(title) LIKE ?",
                    (f"%{str(t_room).lower()}%",),
                ).fetchall()
            ]
        area_rooms: list[dict[str, Any]] = []
        if t_area:
            area_rooms = [
                dict(r)
                for r in self.db.conn.execute(
                    "SELECT * FROM rooms WHERE LOWER(area) LIKE ?",
                    (f"%{str(t_area).lower()}%",),
                ).fetchall()
            ]
        items: list[dict[str, Any]] = []
        if t_item:
            items = self.db.find_items_by_name_or_keyword(str(t_item))
            for r in self.db.conn.execute(
                "SELECT DISTINCT mob_name FROM mob_drops WHERE LOWER(item_name) LIKE ?",
                (f"%{str(t_item).lower()}%",),
            ).fetchall():
                for sp in self.db.conn.execute(
                    "SELECT * FROM mob_spawns WHERE LOWER(mob_name) LIKE ?",
                    (f"%{str(r['mob_name']).lower()}%",),
                ).fetchall():
                    spawn_rooms.append(dict(sp))

        return {
            "spawn_rooms": spawn_rooms,
            "npc_rooms": npc_rooms,
            "target_rooms": target_rooms,
            "area_rooms": area_rooms,
            "items": items,
            "catalog_rooms": [],
            "hidden_item_rooms": [],
        }

    def recheck_blocked_goals(self) -> dict[str, Any]:
        """Re-evaluate blocked quests, quest catalog, flagged unidentified items, and boss rooms."""
        # 1. Quest catalog re-linking
        qc = self.quest_catalog or QuestCatalogManager(self.db)
        catalog_still_needs_review = qc.link_all_catalog_quests()

        # 2. Re-match pending quest_samples against updated quest_patterns
        samples_matched = 0
        for sample in self.db.get_quest_samples(needs_review=True):
            cls_res = self._classify_text_against_db_patterns(sample["text"])
            if cls_res.get("pattern_id") is not None:
                self.db.update_quest_sample_outcome(
                    sample["text"],
                    sample.get("outcome") or "matched",
                    matched_pattern_id=int(cls_res["pattern_id"]),
                    needs_review=False,
                )
                samples_matched += 1

        # 3. Re-evaluate quests marked needs_review=1
        unblocked_quests: list[str] = []
        for q in self.db.get_quests_needing_review():
            raw_txt = str(
                q.get("raw_assignment_text") or q.get("raw_line") or q.get("name") or ""
            ).strip()
            try:
                reqs = json.loads(q.get("requirements_json") or "{}")
                if not isinstance(reqs, dict):
                    reqs = {}
            except Exception:
                reqs = {}

            qtype = str(q.get("quest_type") or "other")
            t_mob = q.get("target_mob") or reqs.get("target_mob")
            t_item = q.get("target_item") or reqs.get("target_item")
            t_area = q.get("target_area") or reqs.get("target_area")
            t_npc = reqs.get("target_npc")
            t_room = reqs.get("target_room")

            cls_res = self._classify_text_against_db_patterns(raw_txt)
            if cls_res.get("pattern_id") is not None:
                qtype = str(cls_res["quest_type"])
                ent = cls_res.get("entities") or {}
                t_mob = t_mob or ent.get("mob")
                t_item = t_item or ent.get("item")
                t_area = t_area or ent.get("area")
                t_npc = t_npc or ent.get("npc")
                t_room = t_room or ent.get("room")

            probe_q = {
                **q,
                "quest_type": qtype,
                "target_mob": t_mob,
                "target_item": t_item,
                "target_area": t_area,
                "requirements_json": json.dumps(
                    {
                        **reqs,
                        "target_mob": t_mob,
                        "target_item": t_item,
                        "target_area": t_area,
                        "target_npc": t_npc,
                        "target_room": t_room,
                    }
                ),
            }
            resolved = self._resolve_quest_targets_fallback(probe_q)
            has_route_target = bool(
                resolved.get("spawn_rooms")
                or resolved.get("target_rooms")
                or resolved.get("npc_rooms")
                or resolved.get("hidden_item_rooms")
                or resolved.get("catalog_rooms")
                or (resolved.get("area_rooms") and (t_mob or t_item or qtype == "visit_location"))
            )
            actionable_type = qtype != "other" or bool(t_mob or t_item or t_npc or t_room)
            if actionable_type and has_route_target:
                updated_reqs = {
                    **reqs,
                    "quest_type": qtype,
                    **({"target_mob": t_mob} if t_mob else {}),
                    **({"target_item": t_item} if t_item else {}),
                    **({"target_area": t_area} if t_area else {}),
                    **({"target_npc": t_npc} if t_npc else {}),
                    **({"target_room": t_room} if t_room else {}),
                }
                steps_out = None
                if self.quests is not None and hasattr(self.quests, "_build_steps_for_quest"):
                    steps_out = self.quests._build_steps_for_quest(
                        objective_type=str(q.get("objective_type") or qtype),
                        quest_type=qtype,
                        target_area=t_area,
                        target_mob=t_mob,
                        target_item=t_item,
                        target_npc=t_npc,
                        target_room=t_room,
                        status="pending",
                    )
                self.db.conn.execute(
                    """
                    UPDATE quests
                    SET target_mob = COALESCE(?, target_mob),
                        target_item = COALESCE(?, target_item),
                        target_area = COALESCE(?, target_area)
                    WHERE LOWER(name) = LOWER(?)
                    """,
                    (t_mob, t_item, t_area, q["name"]),
                )
                self.db.update_quest_status(
                    q["name"],
                    "pending",
                    requirements=updated_reqs,
                    steps=steps_out,
                    needs_review=False,
                    review_reason="",
                    quest_type=qtype,
                )
                unblocked_quests.append(q["name"])

        # 4. Re-check flagged unidentified items
        flagged = list(self.db.get_kv("unidentified_items_flagged", []) or [])
        can_identify = False
        if self.equipment is not None and hasattr(self.equipment, "is_identify_capable"):
            can_identify = bool(self.equipment.is_identify_capable())
        elif self.catalogue is not None and hasattr(self.catalogue, "is_identify_capable"):
            can_identify = bool(self.catalogue.is_identify_capable())
        else:
            st = self.db.get_character_state()
            cls = st.get("class_name")
            lvl = int(st.get("level") or 1)
            if cls and self.db.character_has_usable_skill(
                cls, "identify", lvl, char_name=st.get("char_name")
            ):
                can_identify = True
            else:
                row_book = self.db.conn.execute(
                    """
                    SELECT COUNT(*) AS c FROM consumables
                    WHERE role = 'identify' AND needs_verification = 0
                      AND identified = 1 AND use_verb IN ('read', 'recite') AND count > 0
                    """
                ).fetchone()
                can_identify = bool(
                    (row_book and int(row_book["c"]) > 0)
                    or self.db.get_kv("book_of_the_lands_verified")
                )

        remaining_flagged: list[str] = []
        already_identified: list[str] = []
        ready_to_identify: list[str] = []
        for entry in flagged:
            matches = self.db.find_items_by_name_or_keyword(str(entry))
            is_id_now = any(bool(m.get("stats")) for m in matches)
            if is_id_now:
                for m in matches:
                    self.db.mark_identify_queue_done(m["item_key"], status="done")
                already_identified.append(str(entry))
                continue
            remaining_flagged.append(str(entry))
            if can_identify:
                if matches:
                    m0 = matches[0]
                    kw = str(m0.get("keywords") or entry).split()[0].lower()
                    self.db.enqueue_identify_item(
                        m0["item_key"], m0["name"], kw, source="recheck_unblocked"
                    )
                else:
                    ikey = self.db.upsert_item(name=str(entry), keywords=str(entry).lower())
                    kw = str(entry).strip().split()[-1].lower()
                    self.db.enqueue_identify_item(
                        ikey, str(entry), kw, source="recheck_unblocked"
                    )
                ready_to_identify.append(str(entry))

        if len(remaining_flagged) != len(flagged):
            self.db.set_kv("unidentified_items_flagged", remaining_flagged)
        if ready_to_identify:
            self.db.set_kv("identify_unblocked", True)

        # 5. Clear boss_danger_rooms if bosses.check_readiness() now reports ready
        cleared_boss_rooms: list[str] = []
        boss_rooms = dict(self.db.get_kv("boss_danger_rooms", {}) or {})
        if self.bosses is not None and boss_rooms:
            for rkey, boss_name in list(boss_rooms.items()):
                try:
                    rd = self.bosses.check_readiness(boss_name, target_room_key=rkey)
                except Exception:
                    continue
                if rd.get("ready"):
                    boss_rooms.pop(rkey, None)
                    cleared_boss_rooms.append(rkey)
                    self.db.conn.execute(
                        """
                        UPDATE rooms
                        SET dangerous = 0, danger_reason = NULL
                        WHERE room_key = ? AND aggro_on_entry = 0
                        """,
                        (rkey,),
                    )
            if cleared_boss_rooms:
                self.db.conn.commit()
                self.db.set_kv("boss_danger_rooms", boss_rooms)

        # 6. Re-evaluate Phase 2B blocked/conditional exits via evaluate_exit_reprobe()
        # Preserves permanent blocks, UTC cooldowns, and failure_context_json anti-repeat state;
        # traversal still goes strictly through CommandGate / WorldMapper.
        blocked_exits_checked = 0
        reprobable_exits: list[dict[str, Any]] = []
        blocked_exit_rows = self.db.conn.execute(
            """
            SELECT * FROM room_exits
            WHERE COALESCE(is_permanent, 0) = 0
              AND (failure_category IS NOT NULL OR blocked_reason IS NOT NULL OR is_locked = 1)
            """
        ).fetchall()
        if blocked_exit_rows:
            exit_ctx = self.db.get_exit_evaluation_context()
            now_utc = self._now_utc()
            for ex_row in blocked_exit_rows:
                ex_dict = dict(ex_row)
                blocked_exits_checked += 1
                rep = self.db.evaluate_exit_reprobe(
                    ex_dict,
                    context=exit_ctx,
                    now_utc=now_utc,
                )
                if rep.get("should_reprobe") and not rep.get("is_permanent"):
                    reprobable_exits.append(
                        {
                            "from_room_key": ex_dict["from_room_key"],
                            "direction": ex_dict["direction"],
                            "to_room_key": ex_dict.get("to_room_key"),
                            "category": rep.get("category") or ex_dict.get("failure_category"),
                            "trigger": rep.get("trigger"),
                            "reason": rep.get("reason"),
                        }
                    )
            if reprobable_exits:
                self.db.invalidate_edges_cache()

        return {
            "catalog_needs_review": catalog_still_needs_review,
            "samples_matched": samples_matched,
            "unblocked_quests": unblocked_quests,
            "already_identified_items": already_identified,
            "ready_to_identify_items": ready_to_identify,
            "identify_capable": can_identify,
            "cleared_boss_rooms": cleared_boss_rooms,
            "blocked_exits_checked": blocked_exits_checked,
            "reprobable_exits": reprobable_exits,
            "reprobable_exits_count": len(reprobable_exits),
        }
