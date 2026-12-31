"""Autonomous Learning Loop, Zone Trends & 30-Minute Progress Reporter (Python 3.10+ stdlib only).

Part C:
1. Tracks xp/hr per zone, deaths, resource waste, practice progress, and gear score
   in SQLite (`zone_metrics`, `learning_snapshots`) with trends.
2. Feeds trends back into:
   - Planner zone choice (`choose_best_zone`), switching away from declining XP zones.
   - Combat rotation (`skills.build_combat_rotation` when waste/deaths spike).
   - Repeat-kill variety cycle when recent XP rate drops.
3. Writes a structured progress report text file every 30 minutes (`1800s`)
   containing level, xp/hr, deaths, current area, task, skills practiced %, and gear score.
"""

from __future__ import annotations

import json
import logging
import re
import statistics
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional

from dod_bot_pkg.db import BotDatabase, valid_utc_epoch

logger = logging.getLogger("dod_learning")

PROGRESS_REPORT_INTERVAL_SEC = 1800.0  # 30 minutes


@dataclass
class ZoneChoice:
    recommended_area: Optional[str]
    should_switch: bool
    reason: str
    scores: dict[str, float] = field(default_factory=dict)


class LearningEngine:
    """Computes performance trends and feeds them into zone choice, rotation, and variety cycles."""

    def __init__(
        self,
        db: BotDatabase,
        *,
        report_path: str | Path = "docs/progress_report.txt",
        watchdog_report_path: str | Path = "docs/watchdog_report.txt",
        knowledge_report_path: str | Path = "docs/knowledge_report.txt",
        equipment: Optional[Any] = None,
        bosses: Optional[Any] = None,
        self_improver: Optional[Any] = None,
        mastery: Optional[Any] = None,
        live_intel: Optional[Any] = None,
        knowledge: Optional[Any] = None,
        world_intel: Optional[Any] = None,
        clock: Optional[Callable[[], float]] = None,
        wall_clock: Optional[Callable[[], float]] = None,
        report_interval_sec: float = PROGRESS_REPORT_INTERVAL_SEC,
    ) -> None:
        self.db = db
        self.report_path = Path(report_path)
        self.watchdog_report_path = Path(watchdog_report_path)
        self.knowledge_report_path = Path(knowledge_report_path)
        self.equipment = equipment
        self.bosses = bosses
        self.self_improver = self_improver
        self.mastery = mastery
        self.live_intel = live_intel
        self.knowledge = knowledge
        self.world_intel = world_intel
        self._monotonic_clock = clock
        self._clock = clock or time.monotonic
        self._wall_clock = wall_clock
        self.report_interval_sec = float(report_interval_sec)
        self._last_report_ts: Optional[float] = None

    def _now_utc(self) -> float:
        if self._wall_clock is not None:
            return float(self._wall_clock())
        if self._monotonic_clock is None or self._monotonic_clock is time.monotonic:
            return float(time.time())
        val = float(self._clock())
        if val >= 1_000_000_000.0:
            return val
        return 1_700_000_000.0 + val

    # ------------------------------------------------------------------
    # 1. Aggregate Zone XP/hr, Deaths, Waste, Practice %, Gear Score & Trends
    # ------------------------------------------------------------------
    def refresh_zone_metrics(self) -> list[dict[str, Any]]:
        rows = self.db.get_combat_logs()
        by_area: dict[str, list[dict[str, Any]]] = {}
        for r in rows:
            area = str(r.get("area") or "Unknown Area").strip() or "Unknown Area"
            by_area.setdefault(area, []).append(r)

        results: list[dict[str, Any]] = []
        for area, logs in by_area.items():
            kills = sum(1 for l in logs if l.get("result") == "victory")
            deaths = sum(1 for l in logs if l.get("result") == "death")
            total_xp = sum(int(l.get("xp_gained") or 0) for l in logs)
            total_time = sum(max(1.0, float(l.get("time_to_kill_sec") or 1.0)) for l in logs)
            total_res = sum(int(l.get("resource_used") or 0) for l in logs)

            waste_events = 0
            for l in logs:
                try:
                    acts = json.loads(l.get("actions_json") or "[]")
                except json.JSONDecodeError:
                    acts = []
                waste_events += sum(1 for a in acts if str(a).startswith("FAILED:"))
                if int(l.get("resource_used") or 0) >= 30 and int(l.get("damage_dealt_events") or 0) <= 1:
                    waste_events += 1

            xp_per_hour = round((total_xp / max(1.0, total_time)) * 3600.0, 2)

            # Trend: compare recent trailing window against earlier baseline window
            split = max(1, len(logs) // 2)
            earlier = logs[:split]
            recent = logs[-split:]
            early_time = sum(max(1.0, float(l.get("time_to_kill_sec") or 1.0)) for l in earlier)
            early_xp = sum(int(l.get("xp_gained") or 0) for l in earlier)
            early_xphr = (early_xp / max(1.0, early_time)) * 3600.0

            rec_time = sum(max(1.0, float(l.get("time_to_kill_sec") or 1.0)) for l in recent)
            rec_xp = sum(int(l.get("xp_gained") or 0) for l in recent)
            recent_xphr = round((rec_xp / max(1.0, rec_time)) * 3600.0, 2)

            trend = round(recent_xphr - early_xphr, 2) if len(logs) >= 2 else 0.0

            self.db.upsert_zone_metrics(
                area=area,
                kills=kills,
                deaths=deaths,
                total_xp=total_xp,
                total_time_sec=total_time,
                total_resource_used=total_res,
                waste_events=waste_events,
                xp_per_hour=xp_per_hour,
                recent_xp_per_hour=recent_xphr,
                trend=trend,
            )
            results.append(
                {
                    "area": area,
                    "kills": kills,
                    "deaths": deaths,
                    "total_xp": total_xp,
                    "xp_per_hour": xp_per_hour,
                    "recent_xp_per_hour": recent_xphr,
                    "trend": trend,
                    "waste_events": waste_events,
                }
            )
        return results

    def compute_practice_progress(self) -> dict[str, Any]:
        st = self.db.get_character_state()
        cname = st.get("char_name")
        cls = st.get("class_name")
        skills = self.db.get_character_skills(cname, cls)
        if not skills and cls:
            # Check skills without strict char_name match
            rows = self.db.conn.execute(
                "SELECT * FROM character_skills WHERE LOWER(class_name) = LOWER(?) ORDER BY unlocked_level ASC",
                (cls,),
            ).fetchall()
            skills = [dict(r) for r in rows]
        elif not skills:
            rows = self.db.conn.execute(
                "SELECT * FROM character_skills ORDER BY unlocked_level ASC"
            ).fetchall()
            skills = [dict(r) for r in rows]

        if not skills:
            return {"avg_pct": 0.0, "count": 0, "summary": "none (0%)", "skills": []}

        avg_pct = round(
            sum(float(s.get("current_pct") or 0) for s in skills) / len(skills),
            1,
        )
        summary = ", ".join(f"{s['skill_name']}:{s['current_pct']}%" for s in skills[:10])
        return {"avg_pct": avg_pct, "count": len(skills), "summary": summary, "skills": skills}

    def compute_gear_score(self) -> float:
        gear = self.db.get_equipped_gear()
        return round(sum(float(g.get("score") or 0.0) for g in gear), 2)

    def record_snapshot(self, current_area: Optional[str] = None) -> int:
        zones = self.refresh_zone_metrics()
        st = self.db.get_character_state()
        area = current_area or st.get("room_area") or "Unknown"

        total_deaths = sum(z["deaths"] for z in zones)
        total_waste = sum(z["waste_events"] for z in zones)
        cur_z = next((z for z in zones if z["area"].lower() == str(area).lower()), None)
        xp_hr = cur_z["recent_xp_per_hour"] if cur_z else (max((z["xp_per_hour"] for z in zones), default=0.0))
        trend = cur_z["trend"] if cur_z else 0.0

        prac = self.compute_practice_progress()
        gscore = self.compute_gear_score()
        return self.db.insert_learning_snapshot(
            area=area,
            xp_per_hour=xp_hr,
            deaths=total_deaths,
            waste_events=total_waste,
            practice_pct_avg=prac["avg_pct"],
            gear_score=gscore,
            trend=trend,
        )

    @staticmethod
    def parse_reward_values(rewards_text: Optional[str]) -> dict[str, int]:
        if not rewards_text:
            return {"xp": 0, "qp": 0, "gold": 0}
        text = rewards_text.lower()
        xp = 0
        qp = 0
        gold = 0
        m_xp = re.search(r"(\d+)\s*(?:xp|exp|experience(?:\s+points?)?)\b", text)
        if m_xp:
            xp = int(m_xp.group(1))
        m_qp = re.search(r"(\d+)\s*(?:qp|quest\s+points?)\b", text)
        if m_qp:
            qp = int(m_qp.group(1))
        m_gold = re.search(r"(\d+)\s*(?:gold|coins?)\b", text)
        if m_gold:
            gold = int(m_gold.group(1))
        return {"xp": xp, "qp": qp, "gold": gold}

    def record_quest_completion(
        self,
        *,
        quest_name: str,
        area: Optional[str] = None,
        xp_gained: Optional[int] = None,
        qp_gained: Optional[int] = None,
        gold_gained: Optional[int] = None,
        duration_sec: float = 60.0,
        rewards_text: Optional[str] = None,
    ) -> dict[str, Any]:
        parsed = self.parse_reward_values(rewards_text)
        xp = int(xp_gained if xp_gained is not None else parsed["xp"])
        qp = int(qp_gained if qp_gained is not None else parsed["qp"])
        gold = int(gold_gained if gold_gained is not None else parsed["gold"])
        dur = max(1.0, float(duration_sec))
        self.db.record_quest_completion_reward(
            quest_name=quest_name,
            area=area,
            xp_gained=xp,
            qp_gained=qp,
            gold_gained=gold,
            duration_sec=dur,
            rewards_text=rewards_text,
        )
        metrics = self.get_quest_metrics()
        self.record_snapshot(current_area=area)
        return metrics

    def get_quest_metrics(self) -> dict[str, Any]:
        logs = self.db.get_quest_completion_logs()
        total_xp = sum(int(r.get("xp_gained") or 0) for r in logs)
        total_qp = sum(int(r.get("qp_gained") or 0) for r in logs)
        total_gold = sum(int(r.get("gold_gained") or 0) for r in logs)
        total_time = sum(max(1.0, float(r.get("duration_sec") or 1.0)) for r in logs)
        quest_xp_per_hr = round((total_xp / total_time) * 3600.0, 2) if logs else 0.0

        zones = self.db.get_zone_metrics()
        best_hunt_xphr = max((float(z.get("recent_xp_per_hour") or 0.0) for z in zones), default=0.0)
        return {
            "quests_completed": len(logs),
            "total_quest_xp": total_xp,
            "total_quest_points": total_qp,
            "total_gold": total_gold,
            "quest_xp_per_hour": quest_xp_per_hr,
            "best_hunting_xp_per_hour": best_hunt_xphr,
            "quest_beats_hunting": quest_xp_per_hr >= best_hunt_xphr if logs else False,
        }

    # ------------------------------------------------------------------
    # 1b. XP/min Target & Zone Ranking (`kill_history` + `perf_metrics`)
    # ------------------------------------------------------------------
    def _perf_totals_by_area(self) -> tuple[dict[str, float], dict[str, float]]:
        travel_by_area: dict[str, float] = {}
        rest_by_area: dict[str, float] = {}
        state = self.db.get_character_state()
        char_name = str(state.get("char_name") or "").strip()
        char_key = char_name.lower() if char_name else "__unassigned__"
        class_name = str(state.get("class_name") or "").strip()
        class_key = class_name.lower() if class_name else "__unassigned__"
        columns = {
            row["name"]
            for row in self.db.conn.execute("PRAGMA table_info(perf_metrics)").fetchall()
        }
        if not {"char_key", "class_key"}.issubset(columns):
            return travel_by_area, rest_by_area
        for row in self.db.conn.execute(
            """
            SELECT metric_type, COALESCE(area, 'Unknown Area') AS area_name,
                   SUM(duration_sec) AS total_sec
            FROM perf_metrics
            WHERE metric_type IN ('travel', 'rest') AND char_key = ? AND class_key = ?
            GROUP BY metric_type, COALESCE(area, 'Unknown Area')
            """,
            (char_key, class_key),
        ).fetchall():
            aname = str(row["area_name"]).strip().lower()
            if row["metric_type"] == "travel":
                travel_by_area[aname] = travel_by_area.get(aname, 0.0) + float(row["total_sec"] or 0.0)
            else:
                rest_by_area[aname] = rest_by_area.get(aname, 0.0) + float(row["total_sec"] or 0.0)
        return travel_by_area, rest_by_area

    def _repeat_kill_penalty_factor(
        self, mob_name: str, recent_kills: list[dict[str, Any]], *,
        char_key: str, class_key: str, player_level: int,
    ) -> tuple[float, bool]:
        # Zero XP may be a legitimate no-XP kill or an older unobserved-XP record.
        # It is not evidence of a repeat-XP penalty; use the latest positive sample.
        positive_kills = [
            item for item in recent_kills
            if item.get("xp_gained") is not None and int(item.get("xp_gained") or 0) > 0
        ]
        if not positive_kills:
            return 1.0, False
        row = self.db.conn.execute(
            """
            SELECT avg_xp, samples FROM mob_xp_baselines_by_character_class
            WHERE LOWER(mob_name) = LOWER(?) AND char_key = ? AND class_key = ? AND player_level = ?
            """,
            (mob_name.strip(), char_key, class_key, player_level),
        ).fetchone()
        latest_xp = int(positive_kills[-1].get("xp_gained") or 0)
        pen_target = self.db.get_class_kv("variety_cycle_recommended_for")
        if pen_target and str(pen_target).strip().lower() == mob_name.strip().lower():
            if row and float(row["avg_xp"]) > 0 and latest_xp > 0:
                return max(0.20, min(0.65, latest_xp / float(row["avg_xp"]))), True
            return 0.50, True
        if row and int(row["samples"]) >= 2 and float(row["avg_xp"]) > 0:
            ratio = latest_xp / float(row["avg_xp"])
            if ratio < 0.65:
                return max(0.20, ratio), True
        return 1.0, False

    def rank_targets_by_xp_per_minute(
        self, *, player_level: Optional[int] = None
    ) -> list[dict[str, Any]]:
        """Rank mobs by avg_xp / (avg_ttk + travel_share + rest_share) with repeat-kill penalty."""
        st_now = self.db.get_character_state()
        char_name = str(st_now.get("char_name") or "").strip()
        char_key = char_name.lower() if char_name else "__unassigned__"
        class_name = str(st_now.get("class_name") or "").strip()
        class_key = class_name.lower() if class_name else "__unassigned__"
        effective_level = int(player_level if player_level is not None else (st_now.get("level") or 1))
        columns = {
            row["name"]
            for row in self.db.conn.execute("PRAGMA table_info(kill_history)").fetchall()
        }
        baseline_table = self.db.conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='mob_xp_baselines_by_character_class'"
        ).fetchone()
        if not {"char_key", "player_level", "class_key"}.issubset(columns) or not baseline_table:
            return []
        kills = self.db.conn.execute(
            """
            SELECT * FROM kill_history
            WHERE char_key = ? AND class_key = ? AND player_level = ?
            ORDER BY id ASC
            """,
            (char_key, class_key, effective_level),
        ).fetchall()
        if not kills:
            return []

        travel_by_area, rest_by_area = self._perf_totals_by_area()
        area_kill_counts: dict[str, int] = {}
        grouped: dict[tuple[str, str], list[dict[str, Any]]] = {}

        for r in kills:
            d = dict(r)
            area = str(d.get("area") or "Unknown Area").strip() or "Unknown Area"
            area_low = area.lower()
            # Every observed kill consumes travel/rest time, even when its XP is
            # zero or was not captured. Only positive XP observations contribute
            # to the target's XP and TTK estimate.
            area_kill_counts[area_low] = area_kill_counts.get(area_low, 0) + 1
            mob = str(d.get("mob_name") or "unknown").strip()
            if int(d.get("xp_gained") or 0) <= 0 or self.db.is_mob_zero_xp(mob, effective_level):
                continue
            grouped.setdefault((mob, area), []).append(d)

        rt_until = valid_utc_epoch(self.db.get_kv("race_trouble_until"))
        prefer_align_lower = False
        if rt_until is not None and int(st_now.get("alignment") or 0) > 0:
            prefer_align_lower = self._now_utc() < rt_until
        elif self.db.get_kv("race_trouble_until") is None and self.db.get_kv("race_trouble_active") and int(st_now.get("alignment") or 0) > 0:
            prefer_align_lower = True

        align_rows: dict[str, int] = {}
        if prefer_align_lower:
            align_kv = self.db.get_kv("mob_align_deltas") or {}
            if isinstance(align_kv, dict):
                for mk, mv in align_kv.items():
                    try:
                        align_rows[str(mk).strip().lower()] = int(round(float(mv)))
                    except (TypeError, ValueError):
                        pass
            for kr in kills:
                # sqlite3.Row supports keyed indexing but not dict.get(); normalize
                # the row before applying optional-field logic.
                kill_row = dict(kr)
                est = self._estimate_align_shift_from_label(kill_row.get("mob_alignment"))
                mob_name = str(kill_row.get("mob_name") or "").strip()
                if est != 0 and mob_name:
                    align_rows.setdefault(mob_name.lower(), est)
            for mr in self.db.conn.execute(
                "SELECT name, mob_alignment FROM mobs WHERE mob_alignment IS NOT NULL"
            ).fetchall():
                est = self._estimate_align_shift_from_label(mr["mob_alignment"])
                if est != 0 and mr["name"]:
                    align_rows.setdefault(str(mr["name"]).strip().lower(), est)

        ranked: list[dict[str, Any]] = []
        for (mob, area), rows in grouped.items():
            if player_level is not None and not self._is_zone_safe_for_level(area, player_level):
                continue
            if hasattr(self.db, "is_mob_zero_xp") and self.db.is_mob_zero_xp(mob, effective_level):
                continue
            xp_rows = [
                item for item in rows
                if item.get("xp_gained") is not None and int(item.get("xp_gained") or 0) > 0
            ]
            if not xp_rows:
                continue
            area_low = area.lower()
            area_kills = max(1, area_kill_counts.get(area_low, len(rows)))
            # Preserve all observed kills for the count, but do not let missing/zero
            # XP values dilute the positive XP average or create a false repeat penalty.
            raw_avg_xp = sum(int(x.get("xp_gained") or 0) for x in xp_rows) / len(xp_rows)
            pen_factor, penalized = self._repeat_kill_penalty_factor(
                mob, xp_rows, char_key=char_key, class_key=class_key, player_level=effective_level
            )
            eff_avg_xp = raw_avg_xp * pen_factor

            ttk_vals = [float(x["time_to_kill_sec"]) for x in xp_rows if x.get("time_to_kill_sec") is not None]
            avg_ttk = (sum(ttk_vals) / len(ttk_vals)) if ttk_vals else 1.0
            travel_share = travel_by_area.get(area_low, 0.0) / area_kills
            rest_share = rest_by_area.get(area_low, 0.0) / area_kills

            denom = max(0.5, avg_ttk + travel_share + rest_share)
            xp_per_sec = eff_avg_xp / denom
            xp_per_min = round(xp_per_sec * 60.0, 2)
            align_shift_est = align_rows.get(mob.lower(), 0)
            align_bonus = 1.25 if (prefer_align_lower and align_shift_est < 0) else 1.0
            ranked.append(
                {
                    "mob_name": mob,
                    "area": area,
                    "kills": len(rows),
                    "avg_xp": round(eff_avg_xp, 2),
                    "raw_avg_xp": round(raw_avg_xp, 2),
                    "repeat_penalized": penalized,
                    "penalty_factor": round(pen_factor, 3),
                    "avg_ttk_sec": round(avg_ttk, 3),
                    "travel_share_sec": round(travel_share, 3),
                    "rest_share_sec": round(rest_share, 3),
                    "xp_per_minute": round(xp_per_min * align_bonus, 2),
                    "align_shift": align_shift_est,
                }
            )

        ranked.sort(key=lambda r: (r["xp_per_minute"], r["avg_xp"]), reverse=True)
        self.db.set_class_kv("target_xp_per_min_ranking", ranked[:25])
        return ranked

    @staticmethod
    def _estimate_align_shift_from_label(label: Optional[str]) -> int:
        low = str(label or "").strip().lower()
        if not low:
            return 0
        try:
            val = float(low)
            if val > 0:
                return -15
            if val < 0:
                return 15
            return 0
        except ValueError:
            pass
        if any(tok in low for tok in ("good", "angelic", "saintly", "devout", "noble", "virtuous", "righteous")):
            return -15
        if any(tok in low for tok in ("evil", "satanic", "demonic", "wicked", "vile", "cruel", "diabolic")):
            return 15
        return 0

    def rank_align_lowering_targets(
        self, *, player_level: Optional[int] = None
    ) -> list[dict[str, Any]]:
        """Return safe targets ordered by negative align_shift (used when race_trouble is active)."""
        align_kv = self.db.get_kv("mob_align_deltas") or {}
        state = self.db.get_character_state()
        char_name = str(state.get("char_name") or "").strip()
        char_key = char_name.lower() if char_name else "__unassigned__"
        class_name = str(state.get("class_name") or "").strip()
        class_key = class_name.lower() if class_name else "__unassigned__"
        level = int(player_level if player_level is not None else (state.get("level") or 1))
        columns = {
            row["name"] for row in self.db.conn.execute("PRAGMA table_info(kill_history)").fetchall()
        }
        if not {"char_key", "player_level", "class_key"}.issubset(columns):
            return []
        rows = self.db.conn.execute(
            """
            SELECT kh.mob_name,
                   COALESCE(kh.area, 'Unknown Area') AS area,
                   COALESCE(kh.mob_alignment, m.mob_alignment) AS align_label,
                   COUNT(*) AS samples
            FROM kill_history kh
            LEFT JOIN mobs m ON LOWER(m.name) = LOWER(kh.mob_name)
            WHERE kh.char_key = ? AND kh.class_key = ? AND kh.player_level = ?
            GROUP BY LOWER(kh.mob_name), COALESCE(kh.area, 'Unknown Area')
            """,
            (char_key, class_key, level),
        ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            mname = str(r["mob_name"] or "").strip()
            area = str(r["area"] or "Unknown Area")
            if player_level is not None and not self._is_zone_safe_for_level(area, player_level):
                continue
            shift = 0
            if isinstance(align_kv, dict) and mname.lower() in {str(k).lower() for k in align_kv}:
                for k, v in align_kv.items():
                    if str(k).lower() == mname.lower():
                        try:
                            shift = int(round(float(v)))
                        except (TypeError, ValueError):
                            shift = 0
                        break
            if shift == 0:
                shift = self._estimate_align_shift_from_label(r["align_label"])
            if shift >= 0:
                continue
            out.append(
                {
                    "mob_name": mname,
                    "area": area,
                    "avg_align_shift": round(float(shift), 2),
                    "samples": int(r["samples"]),
                }
            )
        out.sort(key=lambda x: (x["avg_align_shift"], -x["samples"], x["mob_name"]))
        return out

    def rank_zones_by_xp_per_minute(
        self, *, player_level: Optional[int] = None
    ) -> list[dict[str, Any]]:
        """Rank zones by positive XP over all observed combat time for this character/class/level."""
        st = self.db.get_character_state()
        char_name = str(st.get("char_name") or "").strip()
        char_key = char_name.lower() if char_name else "__unassigned__"
        class_name = str(st.get("class_name") or "").strip()
        class_key = class_name.lower() if class_name else "__unassigned__"
        effective_level = int(player_level if player_level is not None else (st.get("level") or 1))
        columns = {
            row["name"]
            for row in self.db.conn.execute("PRAGMA table_info(kill_history)").fetchall()
        }
        baseline_table = self.db.conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='mob_xp_baselines_by_character_class'"
        ).fetchone()
        if not {"char_key", "player_level", "class_key"}.issubset(columns) or not baseline_table:
            return []
        kills = self.db.conn.execute(
            """
            SELECT * FROM kill_history
            WHERE char_key = ? AND class_key = ? AND player_level = ?
            ORDER BY id ASC
            """,
            (char_key, class_key, effective_level),
        ).fetchall()
        if not kills:
            return []

        travel_by_area, rest_by_area = self._perf_totals_by_area()
        by_area: dict[str, list[dict[str, Any]]] = {}
        by_area_mob: dict[str, dict[str, list[dict[str, Any]]]] = {}
        for row in kills:
            item = dict(row)
            area = str(item.get("area") or "Unknown Area").strip() or "Unknown Area"
            mob = str(item.get("mob_name") or "unknown").strip()
            by_area.setdefault(area, []).append(item)
            by_area_mob.setdefault(area, {}).setdefault(mob, []).append(item)

        ranked: list[dict[str, Any]] = []
        for area, rows in by_area.items():
            if player_level is not None and not self._is_zone_safe_for_level(area, player_level):
                continue
            area_low = area.lower()
            n_kills = len(rows)
            if not n_kills:
                continue

            eff_xp_sum = 0.0
            raw_xp_sum = 0.0
            any_penalized = False
            for mob_rows in by_area_mob[area].values():
                m_name = str(mob_rows[-1].get("mob_name") or "unknown")
                # A mob known to award no XP at this level still consumes the
                # combat-time denominator, but contributes nothing to XP/hour.
                if self.db.is_mob_zero_xp(m_name, effective_level):
                    continue
                xp_rows = [
                    item for item in mob_rows
                    if item.get("xp_gained") is not None and int(item.get("xp_gained") or 0) > 0
                ]
                if not xp_rows:
                    continue
                pen_factor, penalized = self._repeat_kill_penalty_factor(
                    m_name, xp_rows, char_key=char_key, class_key=class_key, player_level=effective_level
                )
                any_penalized = any_penalized or penalized
                m_sum = sum(int(item.get("xp_gained") or 0) for item in xp_rows)
                raw_xp_sum += m_sum
                eff_xp_sum += m_sum * pen_factor

            raw_avg_xp = raw_xp_sum / n_kills
            eff_avg_xp = eff_xp_sum / n_kills
            # Zero-XP and XP-unattributed kills still consume combat time in
            # this zone. Count their TTK in the denominator, while XP numerator
            # remains limited to positive observations above.
            ttk_vals = [
                float(item["time_to_kill_sec"])
                for item in rows if item.get("time_to_kill_sec") is not None
            ]
            avg_ttk = (sum(ttk_vals) / len(ttk_vals)) if ttk_vals else 1.0
            travel_share = travel_by_area.get(area_low, 0.0) / n_kills
            rest_share = rest_by_area.get(area_low, 0.0) / n_kills
            denom = max(0.5, avg_ttk + travel_share + rest_share)
            xp_per_min = round((eff_avg_xp / denom) * 60.0, 2)
            ranked.append(
                {
                    "area": area,
                    "kills": n_kills,
                    "avg_xp": round(eff_avg_xp, 2),
                    "raw_avg_xp": round(raw_avg_xp, 2),
                    "repeat_penalized": any_penalized,
                    "avg_ttk_sec": round(avg_ttk, 3),
                    "travel_share_sec": round(travel_share, 3),
                    "rest_share_sec": round(rest_share, 3),
                    "xp_per_minute": xp_per_min,
                }
            )

        ranked.sort(key=lambda row: (row["xp_per_minute"], row["avg_xp"]), reverse=True)
        self.db.set_class_kv("zone_xp_per_min_ranking", ranked[:25])
        return ranked

    # ------------------------------------------------------------------
    # 2. Zone Choice, Combat Rotation & Variety-Cycle Feedback
    # ------------------------------------------------------------------
    def _is_zone_safe_for_level(self, area_name: str, player_level: Optional[int]) -> bool:
        if player_level is None:
            return True
        arow = self.db.get_area(area_name)
        if arow and arow.get("rec_min_level") is not None:
            if int(arow["rec_min_level"]) > int(player_level) + 2:
                return False
        # Avoid zones where all rooms are dangerous
        rooms = self.db.conn.execute(
            "SELECT dangerous FROM rooms WHERE LOWER(area) = LOWER(?)", (area_name,)
        ).fetchall()
        if rooms and all(int(r["dangerous"]) == 1 for r in rooms):
            return False
        return True

    def compute_area_profitability(
        self, area_name: Optional[str] = None
    ) -> dict[str, float]:
        """Compute and persist area profitability_score from XP/hr, deaths, waste, gold, and downtime."""
        self.refresh_zone_metrics()
        travel_by_area, rest_by_area = self._perf_totals_by_area()
        gold_by_area: dict[str, int] = {}
        for row in self.db.get_quest_completion_logs():
            area_key = str(row.get("area") or "Unknown Area").strip().lower()
            gold_by_area[area_key] = gold_by_area.get(area_key, 0) + int(row.get("gold_gained") or 0)

        scores: dict[str, float] = {}
        for zm in self.db.get_zone_metrics():
            area = str(zm.get("area") or "").strip()
            if not area or area == "Unknown Area":
                continue
            if area_name and area.lower() != area_name.strip().lower():
                continue
            alow = area.lower()
            recent_xphr = float(zm.get("recent_xp_per_hour") or zm.get("xp_per_hour") or 0.0)
            trend = float(zm.get("trend") or 0.0)
            deaths = int(zm.get("deaths") or 0)
            waste = int(zm.get("waste_events") or 0)
            kills = max(1, int(zm.get("kills") or 0))
            downtime = travel_by_area.get(alow, 0.0) + rest_by_area.get(alow, 0.0)
            downtime_penalty = (downtime / kills) * 20.0
            gold_bonus = gold_by_area.get(alow, 0) * 0.5
            prof = round(
                recent_xphr + (0.4 * trend) + gold_bonus - (deaths * 2500.0) - (waste * 300.0) - downtime_penalty,
                2,
            )
            scores[area] = prof
            if hasattr(self.db, "update_area_safety"):
                if self.db.get_area(area) is None:
                    self.db.upsert_area(area, "")
                self.db.update_area_safety(area, profitability_score=prof)
        return scores

    def mark_area_worn_out(
        self,
        area_name: str,
        *,
        cooldown_sec: float = 900.0,
        reason: str = "xp_collapsed",
    ) -> dict[str, Any]:
        """Put a depleted hunting area on temporary cooldown without permanently blacklisting it."""
        clean = str(area_name or "").strip()
        if not clean:
            return {"marked": False, "area": clean}
        now_ts = self._now_utc()
        until_ts = now_ts + max(60.0, float(cooldown_sec))
        if self.db.get_area(clean) is None:
            self.db.upsert_area(clean, "")
        if hasattr(self.db, "update_area_safety"):
            self.db.update_area_safety(clean, worn_out_until_utc=until_ts)
        self.db.set_kv(f"area_worn_out_reason:{clean.lower()}", str(reason))
        return {"marked": True, "area": clean, "worn_out_until_utc": until_ts, "reason": reason}

    def is_area_worn_out(
        self, area_name: Optional[str], *, now_utc: Optional[float] = None
    ) -> bool:
        clean = str(area_name or "").strip()
        if not clean:
            return False
        arow = self.db.get_area(clean)
        if not arow or arow.get("worn_out_until_utc") is None:
            return False
        eff_now = float(now_utc) if now_utc is not None else self._now_utc()
        return eff_now < float(arow["worn_out_until_utc"])

    def choose_best_zone(
        self,
        current_area: Optional[str] = None,
        *,
        candidate_areas: Optional[list[str]] = None,
        player_level: Optional[int] = None,
    ) -> ZoneChoice:
        self.refresh_zone_metrics()
        prof_scores = self.compute_area_profitability()
        st = self.db.get_character_state()
        lvl = player_level if player_level is not None else st.get("level")
        cur = current_area or st.get("room_area")

        metrics = {r["area"]: r for r in self.db.get_zone_metrics()}
        area_names: list[str] = list(candidate_areas or [])
        if not area_names:
            for r in self.db.conn.execute("SELECT name FROM areas ORDER BY COALESCE(rec_min_level, 999) ASC").fetchall():
                if r["name"] not in area_names:
                    area_names.append(r["name"])
            for an in metrics:
                if an not in area_names and an != "Unknown Area":
                    area_names.append(an)

        safe_areas = [a for a in area_names if self._is_zone_safe_for_level(a, lvl)]
        if not safe_areas:
            safe_areas = list(area_names)
        non_worn = [a for a in safe_areas if not self.is_area_worn_out(a)]
        if non_worn:
            safe_areas = non_worn

        xp_min_by_area = {
            r["area"].lower(): r
            for r in self.rank_zones_by_xp_per_minute(player_level=lvl)
        }
        scores: dict[str, float] = {}
        for area in safe_areas:
            m = metrics.get(area)
            xpm = xp_min_by_area.get(area.lower())
            if xpm is not None:
                base_xphr = float(xpm["xp_per_minute"]) * 60.0
                if m is not None:
                    trend = float(m["trend"])
                    deaths = int(m["deaths"])
                    waste = int(m["waste_events"])
                    score = base_xphr + (0.6 * trend) - (deaths * 2500.0) - (waste * 300.0)
                else:
                    score = base_xphr
                scores[area] = round(score, 2)
                continue
            if not m:
                # Unexplored safe zone gets neutral exploration baseline
                scores[area] = 500.0
                continue
            recent = float(m["recent_xp_per_hour"])
            trend = float(m["trend"])
            deaths = int(m["deaths"])
            waste = int(m["waste_events"])
            score = recent + (0.6 * trend) - (deaths * 2500.0) - (waste * 300.0)
            if area in prof_scores:
                score = (score + prof_scores[area]) / 2.0
            scores[area] = round(score, 2)

        if not scores:
            return ZoneChoice(recommended_area=cur, should_switch=False, reason="no_candidate_zones", scores={})

        best_area = max(scores, key=lambda a: scores[a])
        cur_m = metrics.get(cur or "")
        bad_trend = False
        cur_worn_out = self.is_area_worn_out(cur)
        reason = f"Best XP trend zone: {best_area} (score={scores[best_area]})"

        if cur_m is not None:
            if (
                float(cur_m["trend"]) < -100.0
                or (float(cur_m["xp_per_hour"]) > 0 and float(cur_m["recent_xp_per_hour"]) < float(cur_m["xp_per_hour"]) * 0.70)
                or int(cur_m["deaths"]) >= 2
                or int(cur_m["waste_events"]) >= 5
            ):
                bad_trend = True

        # Mainland stay hysteresis: avoid switching away from a productive non-hub zone for minor deltas
        cur_is_hub = bool(cur and hasattr(self.db, "is_area_protected_hub") and self.db.is_area_protected_hub(cur))
        cur_score = scores.get(cur or "", 0.0)
        switch_threshold = 250.0 if cur_is_hub else max(600.0, 0.25 * max(0.0, cur_score))

        should_switch = bool(
            cur
            and best_area.lower() != cur.lower()
            and (cur_worn_out or bad_trend or scores[best_area] > cur_score + switch_threshold)
        )
        if should_switch and cur_worn_out:
            reason = f"Area '{cur}' worn_out cooldown active; switching to '{best_area}'"
        elif should_switch and bad_trend:
            reason = (
                f"Bad XP/safety trend in '{cur}' (trend={cur_m['trend']}, "
                f"recent_xp/hr={cur_m['recent_xp_per_hour']}); switching to '{best_area}'"
            )

        self.db.set_class_kv("recommended_hunting_area", best_area if should_switch else (cur or best_area))
        return ZoneChoice(
            recommended_area=best_area,
            should_switch=should_switch,
            reason=reason,
            scores=scores,
        )

    def feed_into_systems(
        self,
        *,
        skills: Optional[Any] = None,
        combat: Optional[Any] = None,
        current_area: Optional[str] = None,
    ) -> dict[str, Any]:
        """Refresh metrics/snapshots and feed into zone choice, combat rotation, and variety cycle."""
        self.record_snapshot(current_area=current_area)
        zone_choice = self.choose_best_zone(current_area=current_area)

        # Feed into combat rotation whenever skill_performance has waste or low scores
        rotation_head = None
        if skills is not None:
            plan = skills.build_combat_rotation()
            rotation_head = plan.combat_actions[0].command_template if plan.combat_actions else None

        # Check recent logs for declining XP -> recommend repeat-kill variety cycle if not set
        variety_target = self.db.get_class_kv("variety_cycle_recommended_for")
        cur_m = (
            self.db.get_zone_metrics(current_area or self.db.get_character_state().get("room_area") or "")
        )
        if not variety_target and cur_m and float(cur_m[0]["trend"]) < -150.0:
            active_mob = self.db.get_kv("active_hunt_target")
            if active_mob:
                self.db.set_class_kv("variety_cycle_recommended_for", active_mob)
                variety_target = active_mob

        # Refresh XP/min target & zone rankings on every kill / system feed
        target_ranks = self.rank_targets_by_xp_per_minute(
            player_level=self.db.get_character_state().get("level")
        )
        zone_ranks = self.rank_zones_by_xp_per_minute(
            player_level=self.db.get_character_state().get("level")
        )
        if target_ranks and not variety_target:
            self.db.set_class_kv("best_xp_per_min_target", target_ranks[0]["mob_name"])

        self_improver_res = None
        if self.self_improver is not None and hasattr(self.self_improver, "review_and_refine"):
            try:
                self_improver_res = self.self_improver.review_and_refine(
                    current_area=current_area
                )
            except Exception as exc:
                logger.debug("SelfImprover review skipped: %s", exc)

        return {
            "zone_choice": zone_choice,
            "rotation_head": rotation_head,
            "variety_target": variety_target,
            "target_ranking": target_ranks,
            "zone_ranking": zone_ranks,
            "self_improver": self_improver_res,
        }

    # ------------------------------------------------------------------
    # 3. 30-Minute Progress Report Text File & Watchdog Report
    # ------------------------------------------------------------------
    @staticmethod
    def _action_for_time_sink(metric_type: str) -> str:
        mt = metric_type.strip().lower()
        if mt == "rest":
            return "Rest only to next-fight threshold and route to fastest regen rooms."
        if mt == "travel":
            return "Ranked zones with travel_share penalty and stayed in highest XP/min zone."
        if mt == "kill":
            return "Selected higher XP/min mobs and updated combat rotation priority."
        if mt == "idle_gap":
            return "Ran remaining help crawl during idle/rest windows and skipped redundant polls."
        if mt == "cmd_latency":
            return "Removed combat/prompt-wait delays and stopped polling score/look when prompt suffices."
        return "Applied general efficiency tuning."

    def analyze_time_sinks_and_actions(self, limit: int = 3) -> list[dict[str, Any]]:
        sinks = self.db.get_top_time_sinks(limit=limit)
        enriched: list[dict[str, Any]] = []
        for s in sinks:
            action = self._action_for_time_sink(s["metric_type"])
            enriched.append({**s, "action_changed": action})
        if enriched:
            self.db.set_class_kv("top_time_sinks_actions", enriched)
        return enriched

    def build_progress_report_text(self, *, task: str = "idle", reason: str = "") -> str:
        zones = self.refresh_zone_metrics()
        st = self.db.get_character_state()
        prac = self.compute_practice_progress()
        gear_score = self.compute_gear_score()
        deaths = sum(z["deaths"] for z in zones)
        area = st.get("room_area") or "Unknown"
        cur_zone = next((z for z in zones if z["area"].lower() == str(area).lower()), None)
        xp_hr = cur_zone["recent_xp_per_hour"] if cur_zone else (
            max((z["xp_per_hour"] for z in zones), default=0.0)
        )
        waste = sum(z["waste_events"] for z in zones)
        ts = datetime.now(timezone.utc).isoformat()
        time_sinks = self.analyze_time_sinks_and_actions(limit=3)

        lines = [
            "=== Dawn of Demise Bot — Progress Report ===",
            f"Timestamp: {ts}",
            f"Character: {st.get('char_name') or 'Unknown'} ({st.get('class_name') or 'Unknown'})",
            f"Level: {st.get('level') if st.get('level') is not None else 'Unknown'}",
            f"XP per hour: {xp_hr}",
            f"Deaths: {deaths}",
            f"Current area: {area}",
            f"Task: {task}",
            f"Reason: {reason}",
            f"Skills practiced %: {prac['avg_pct']}% ({prac['summary']})",
            f"Gear score: {gear_score}",
            f"Resource waste events: {waste}",
            "Top 3 time sinks & actions taken:",
        ]
        if time_sinks:
            for idx, sink in enumerate(time_sinks, start=1):
                lines.append(
                    f"  {idx}. {sink['metric_type']}: total={sink['total_sec']}s "
                    f"events={sink['events']} avg={sink['avg_sec']}s -> Changed: {sink['action_changed']}"
                )
        else:
            lines.append("  - (no perf_metrics recorded yet)")
        lines.append("Zone trends:")
        if zones:
            for z in zones:
                lines.append(
                    f"  - {z['area']}: xp/hr={z['xp_per_hour']} recent={z['recent_xp_per_hour']} "
                    f"trend={z['trend']} kills={z['kills']} deaths={z['deaths']} waste={z['waste_events']}"
                )
        else:
            lines.append("  - (no combat zone data yet)")
        exps = self.db.get_strategy_experiments(limit=5)
        lines.append("Strategy experiments:")
        if exps:
            for e in exps:
                lines.append(
                    f"  - [{e['status']}] {e['domain']}/{e['scope']} {e['hypothesis']} "
                    f"({e['trial_samples']}/{e['target_samples']} base={e['baseline_metric']} trial={e['trial_metric']})"
                )
        else:
            lines.append("  - (none yet)")
        lessons = self.db.get_process_lessons(limit=5)
        lines.append("Top process lessons:")
        if lessons:
            for l in lessons:
                lines.append(
                    f"  - {l['lesson_key']} (conf={l['confidence']} wins={l['wins']} reg={l['regressions']}): {l['action_json']}"
                )
        else:
            lines.append("  - (none yet)")
        return "\n".join(lines) + "\n"

    def write_progress_report(
        self,
        *,
        task: str = "idle",
        reason: str = "",
        report_path: Optional[str | Path] = None,
    ) -> Path:
        target = Path(report_path) if report_path is not None else self.report_path
        target.parent.mkdir(parents=True, exist_ok=True)
        text = self.build_progress_report_text(task=task, reason=reason)
        target.write_text(text, encoding="utf-8")
        self._last_report_ts = self._now_utc()
        self.db.set_kv("last_progress_report_ts_utc", self._last_report_ts)
        return target

    def maybe_write_progress_report(
        self,
        *,
        task: str = "idle",
        reason: str = "",
        report_path: Optional[str | Path] = None,
    ) -> Optional[Path]:
        now_u = self._now_utc()
        if self._last_report_ts is None:
            saved_utc = valid_utc_epoch(self.db.get_kv("last_progress_report_ts_utc"))
            if saved_utc is None:
                saved_legacy = valid_utc_epoch(self.db.get_kv("last_progress_report_ts"))
                saved_utc = saved_legacy
            if saved_utc is not None and saved_utc <= (now_u + 300.0):
                self._last_report_ts = float(saved_utc)
            else:
                self._last_report_ts = now_u
                self.db.set_kv("last_progress_report_ts_utc", now_u)
                return None

        if (now_u - self._last_report_ts) >= self.report_interval_sec:
            p = self.write_progress_report(task=task, reason=reason, report_path=report_path)
            self.write_knowledge_report()
            if self.mastery is not None and hasattr(self.mastery, "write_mastery_report"):
                try:
                    self.mastery.write_mastery_report()
                except Exception:
                    pass
            return p
        return None

    # ------------------------------------------------------------------
    # 4. Level XP Curve, Time-to-Level, Bottleneck Detection & Knowledge Report
    # ------------------------------------------------------------------
    def record_level_xp(
        self,
        level: int,
        xp_needed: int,
        *,
        xp_cur: Optional[int] = None,
        observed_xp_per_hour: Optional[float] = None,
        area: Optional[str] = None,
    ) -> dict[str, Any]:
        lvl = int(level)
        needed = max(0, int(xp_needed))
        obs_xphr = observed_xp_per_hour
        best_zone = area
        if obs_xphr is None or best_zone is None:
            zone_ests = self.estimate_time_to_level_by_zone(lvl, xp_needed=needed)
            if zone_ests:
                if best_zone is None:
                    best_zone = zone_ests[0]["area"]
                if obs_xphr is None:
                    obs_xphr = zone_ests[0]["xp_per_hour"]
        est_ttl = None
        if obs_xphr and obs_xphr > 0 and needed > 0:
            est_ttl = round((needed / (float(obs_xphr) / 3600.0)), 2)

        self.db.upsert_level_xp_curve(
            level=lvl,
            xp_needed=needed,
            xp_cur_seen=xp_cur,
            observed_xp_per_hour=obs_xphr,
            est_time_to_level_sec=est_ttl,
            best_zone=best_zone,
        )
        rows = self.analyze_level_curve()
        for r in rows:
            if int(r["level"]) == lvl:
                return r
        return {"level": lvl, "xp_needed": needed, "is_bottleneck": False}

    def estimate_time_to_level_by_zone(
        self,
        level: int,
        *,
        xp_needed: Optional[int] = None,
    ) -> list[dict[str, Any]]:
        """Estimate time-to-level per safe zone from XP/min rankings and zone_metrics."""
        needed = xp_needed
        if needed is None:
            row = next(
                (item for item in self.db.get_level_xp_curve() if int(item["level"]) == int(level)),
                None,
            )
            if row:
                needed = int(row["xp_needed"])
            else:
                st = self.db.get_character_state()
                needed = int(st.get("xp_needed") or 0)
        needed = max(1, int(needed or 1))

        by_area: dict[str, dict[str, Any]] = {}
        for z in self.rank_zones_by_xp_per_minute(player_level=level):
            xphr = round(float(z.get("xp_per_minute") or 0.0) * 60.0, 2)
            if xphr <= 0:
                continue
            ttl = round(needed / (xphr / 3600.0), 2)
            by_area[z["area"].lower()] = {
                "area": z["area"],
                "xp_per_hour": xphr,
                "xp_per_minute": float(z["xp_per_minute"]),
                "est_time_to_level_sec": ttl,
                "est_time_to_level_hours": round(ttl / 3600.0, 3),
            }

        self.refresh_zone_metrics()
        for zm in self.db.get_zone_metrics():
            aname = str(zm.get("area") or "").strip()
            if not aname or aname.lower() in by_area:
                continue
            if not self._is_zone_safe_for_level(aname, level):
                continue
            xphr = float(zm.get("recent_xp_per_hour") or zm.get("xp_per_hour") or 0.0)
            if xphr <= 0:
                continue
            ttl = round(needed / (xphr / 3600.0), 2)
            by_area[aname.lower()] = {
                "area": aname,
                "xp_per_hour": round(xphr, 2),
                "xp_per_minute": round(xphr / 60.0, 2),
                "est_time_to_level_sec": ttl,
                "est_time_to_level_hours": round(ttl / 3600.0, 3),
            }

        ranked = list(by_area.values())
        ranked.sort(key=lambda r: (r["est_time_to_level_sec"], -r["xp_per_hour"]))
        return ranked

    def analyze_level_curve(self) -> list[dict[str, Any]]:
        """Compute time-to-level and detect bottleneck levels where XP/hr drops or TTL spikes."""
        st = self.db.get_character_state()
        if st.get("level") is not None and st.get("xp_needed") is not None:
            self.db.upsert_level_xp_curve(
                level=int(st["level"]),
                xp_needed=int(st["xp_needed"]),
                xp_cur_seen=st.get("xp_cur"),
            )

        rows = self.db.get_level_xp_curve()
        if not rows:
            self.db.set_class_kv("bottleneck_levels", [])
            return []

        # Enrich missing XP/hr for levels where zone data is available
        enriched: list[dict[str, Any]] = []
        for r in rows:
            lvl = int(r["level"])
            needed = max(0, int(r["xp_needed"] or 0))
            xphr = float(r.get("observed_xp_per_hour") or 0.0)
            bzone = r.get("best_zone")
            zone_ests = self.estimate_time_to_level_by_zone(lvl, xp_needed=needed or 1)
            if zone_ests:
                if not bzone:
                    bzone = zone_ests[0]["area"]
                if xphr <= 0:
                    xphr = float(zone_ests[0]["xp_per_hour"])
            est_ttl = (
                round(needed / (xphr / 3600.0), 2)
                if (xphr > 0 and needed > 0)
                else r.get("est_time_to_level_sec")
            )
            enriched.append(
                {
                    **r,
                    "level": lvl,
                    "xp_needed": needed,
                    "observed_xp_per_hour": round(xphr, 2),
                    "est_time_to_level_sec": float(est_ttl) if est_ttl is not None else None,
                    "best_zone": bzone,
                }
            )

        pos_xphr = [r["observed_xp_per_hour"] for r in enriched if r["observed_xp_per_hour"] > 0]
        valid_ttl = [r["est_time_to_level_sec"] for r in enriched if r["est_time_to_level_sec"] is not None and r["est_time_to_level_sec"] > 0]
        med_xphr = float(statistics.median(pos_xphr)) if pos_xphr else 0.0
        med_ttl = float(statistics.median(valid_ttl)) if valid_ttl else 0.0

        bottleneck_lvls: list[int] = []
        prev_needed: Optional[int] = None
        for r in enriched:
            reasons: list[str] = []
            xphr = r["observed_xp_per_hour"]
            ttl = r["est_time_to_level_sec"]
            needed = r["xp_needed"]

            if len(pos_xphr) >= 2 and med_xphr > 0 and xphr > 0 and xphr < (med_xphr * 0.65):
                reasons.append(f"xp_per_hour_drop ({xphr:.0f} < 65% of median {med_xphr:.0f})")
            if len(valid_ttl) >= 2 and med_ttl > 0 and ttl is not None and ttl > (med_ttl * 1.8):
                reasons.append(f"time_to_level_spike ({ttl:.0f}s > 1.8x median {med_ttl:.0f}s)")
            if prev_needed is not None and prev_needed > 0 and needed > (prev_needed * 2.2):
                reasons.append(f"xp_needed_spike ({needed} vs prev {prev_needed})")

            is_bn = bool(reasons)
            r["is_bottleneck"] = is_bn
            r["bottleneck_reasons"] = reasons
            if is_bn:
                bottleneck_lvls.append(r["level"])

            self.db.upsert_level_xp_curve(
                level=r["level"],
                xp_needed=needed,
                xp_cur_seen=r.get("xp_cur_seen"),
                observed_xp_per_hour=xphr,
                est_time_to_level_sec=ttl,
                best_zone=r.get("best_zone"),
                is_bottleneck=is_bn,
                notes="; ".join(reasons) if reasons else "normal",
            )
            if needed > 0:
                prev_needed = needed

        self.db.set_class_kv("bottleneck_levels", bottleneck_lvls)
        return enriched

    def is_bottleneck_level(self, level: Optional[int] = None) -> bool:
        st = self.db.get_character_state()
        target_lvl = level if level is not None else st.get("level")
        if target_lvl is None:
            return False
        analyzed = self.analyze_level_curve()
        return any(int(r["level"]) == int(target_lvl) and bool(r.get("is_bottleneck")) for r in analyzed)

    def build_knowledge_report_text(
        self,
        *,
        equipment: Optional[Any] = None,
        bosses: Optional[Any] = None,
    ) -> str:
        eq = equipment or self.equipment
        bs = bosses or self.bosses
        ts = datetime.now(timezone.utc).isoformat()
        st = self.db.get_character_state()

        if eq is not None and hasattr(eq, "build_gear_wishlist"):
            wishlist = eq.build_gear_wishlist()[:10]
        else:
            wishlist = self.db.get_gear_wishlist(limit=10)

        lines = [
            "=== Dawn of Demise Bot — Knowledge Report ===",
            f"Generated: {ts}",
            f"Character: {st.get('char_name') or 'Unknown'} ({st.get('class_name') or 'Unknown'}) Lv {st.get('level') or '?'}",
            "",
            "=== Top 10 Wanted Upgrades ===",
        ]
        if wishlist:
            for idx, w in enumerate(wishlist[:10], start=1):
                drop_pct = (
                    f"{float(w['drop_chance']) * 100.0:.1f}%"
                    if w.get("drop_chance") is not None
                    else "N/A"
                )
                lines.append(
                    f"  {idx}. {w['item_name']} [slot={w['slot']}, +{w['upgrade_value']} "
                    f"(cand={w['candidate_score']} vs eq={w['equipped_score']})] "
                    f"source={w['source_type']}:{w.get('source_name') or 'unknown'} "
                    f"area={w.get('area') or 'Unknown'} diff={w.get('difficulty') or 'Unknown'} "
                    f"drop={drop_pct}"
                )
        else:
            lines.append("  - (no upgrade candidates catalogued yet)")

        lines.extend(["", "=== Hardest Known Bosses & Readiness ==="])
        danger_rows = [
            dict(r)
            for r in self.db.conn.execute(
                """
                SELECT * FROM mob_danger_stats
                ORDER BY is_boss DESC, danger_score DESC, max_burst DESC, deaths DESC
                LIMIT 15
                """
            ).fetchall()
        ]
        if danger_rows:
            for idx, row in enumerate(danger_rows, start=1):
                mname = row["mob_name"]
                status = "UNKNOWN"
                detail = ""
                if bs is not None and hasattr(bs, "check_readiness"):
                    try:
                        rd = bs.check_readiness(mname)
                        status = "READY" if rd.get("ready") else "NOT READY"
                        if rd.get("reasons"):
                            detail = f" reasons=[{'; '.join(rd['reasons'][:3])}]"
                    except Exception:
                        pass
                lines.append(
                    f"  {idx}. {mname}: status={status} danger={row['danger_score']} "
                    f"max_burst={row['max_burst']} deaths={row['deaths']} flees={row['flees']}{detail}"
                )
        else:
            lines.append("  - (no bosses or hard mobs recorded yet)")

        lines.extend(["", "=== Bottleneck Levels ==="])
        curve = self.analyze_level_curve()
        bottlenecks = [r for r in curve if r.get("is_bottleneck")]
        if bottlenecks:
            for r in bottlenecks:
                ttl_str = (
                    f"{float(r['est_time_to_level_sec']):.0f}s"
                    if r.get("est_time_to_level_sec") is not None
                    else "Unknown"
                )
                lines.append(
                    f"  - Level {r['level']}: xp_needed={r['xp_needed']} "
                    f"xp/hr={r['observed_xp_per_hour']} est_ttl={ttl_str} "
                    f"best_zone={r.get('best_zone') or 'Unknown'} "
                    f"reasons=[{'; '.join(r.get('bottleneck_reasons') or [])}] "
                    f"-> Recommend quests, fastest alternative zone, or variety cycle"
                )
        elif curve:
            lines.append(
                f"  - None detected across {len(curve)} recorded level(s)."
            )
        else:
            lines.append("  - (no level XP curve data recorded yet)")

        lines.extend(["", "=== Strategy Experiments ==="])
        exps = self.db.get_strategy_experiments(limit=10)
        if exps:
            for e in exps:
                lines.append(
                    f"  - #{e['id']} [{e['status']}] {e['domain']} ({e['scope']}): "
                    f"{e['hypothesis']} | {e['param_key']}: {e['old_value_json']} -> {e['new_value_json']} "
                    f"| samples={e['trial_samples']}/{e['target_samples']} "
                    f"| base={e['baseline_metric']} trial={e['trial_metric']}"
                )
        else:
            lines.append("  - (no strategy experiments recorded yet)")

        lines.extend(["", "=== Top Process Lessons ==="])
        lessons = self.db.get_process_lessons(limit=10)
        if lessons:
            for l in lessons:
                lines.append(
                    f"  - {l['lesson_key']} [{l['domain']}/{l['scope']}] "
                    f"conf={l['confidence']} wins={l['wins']} reg={l['regressions']} "
                    f"action={l['action_json']}"
                )
        else:
            lines.append("  - (no process lessons recorded yet)")

        if self.mastery is not None and hasattr(self.mastery, "compute_mastery_metrics"):
            try:
                mm = self.mastery.compute_mastery_metrics()
                lines.extend(
                    [
                        "",
                        "=== Mastery Coverage Summary ===",
                        f"  Level: {mm['level']}/{mm['max_mortal_level']} | Glory: {mm['glory']} | Overall Mastery: {mm['overall_mastery_pct']:.2f}%",
                        f"  Areas Explored: {mm['areas_explored_pct']:.2f}% ({mm['areas_reached']}/{mm['areas_total']}) | Frontier-Clear Rooms: {mm['rooms_frontier_clear_pct']:.2f}%",
                        f"  Mobs Catalogued: {mm['mobs_catalogued_pct']:.2f}% ({mm['mobs_catalogued']}/{mm['mobs_total']}) | Items: {mm['items_catalogued_pct']:.2f}% | Shops: {mm['shops_catalogued_pct']:.2f}%",
                        f"  Quests Completed: {mm['quests_completed_pct']:.2f}% ({mm['quests_completed']}/{mm['quests_solvable_total']}, needs_review={mm['quests_needs_review']}) | Helps+Cmds: {mm['helps_and_commands_pct']:.2f}%",
                    ]
                )
            except Exception:
                pass

        try:
            ksum = self.db.get_knowledge_claims_summary()
            lines.extend(
                [
                    "",
                    "=== Knowledge Claims & Provenance ===",
                    f"  Help Topics: {ksum['help_topics_with_body']}/{ksum['help_topics_total']} with body | Active Claims: {ksum['total_active_claims']} | Evidence Rows: {ksum['total_evidence_rows']}",
                    f"  Status: unverified={ksum['by_status'].get('unverified', 0)} ambiguous={ksum['ambiguous_claims']} corroborated={ksum['by_status'].get('corroborated', 0)} refuted={ksum['by_status'].get('refuted', 0)} conflicts={ksum['conflicting_claims']}",
                    f"  Sources: help={ksum['by_source_type'].get('help', 0)} player={ksum['by_source_type'].get('player', 0)} | Unparsed/Ambiguous Segments: {ksum['unparsed_segments']}",
                ]
            )
        except Exception:
            pass

        try:
            li = self.summarize_live_diagnostics()
            lines.extend(
                [
                    "",
                    "=== Live-Data Intelligence & Autonomous Diagnosis ===",
                    f"  Decision Traces: total={li['traces_total']} | by_provenance={li['traces_by_provenance']} | redundant_blocked={li['redundant_commands_blocked']}",
                    f"  Diagnoses: total={li['diagnoses_total']} | by_status={li['diagnoses_by_status']} | by_provenance={li['diagnoses_by_provenance']}",
                    f"  Remediations: {li['remediations_by_status']} | Verifications: {li['verifications_by_outcome']}",
                ]
            )
            for d in li.get("top_open_diagnoses") or []:
                lines.append(
                    f"  - [{d['severity']}/{d['provenance']}] {d['category']} (x{d['recurrence_count']}): "
                    f"{d['responsible_module']}::{d['responsible_symbol']} -> {d['alternative_action']}"
                )
        except Exception:
            pass

        return "\n".join(lines) + "\n"

    def summarize_live_diagnostics(self, limit: int = 5) -> dict[str, Any]:
        """Return persistent diagnosis, trace, remediation, and provenance counts."""
        summary = (
            self.live_intel.get_summary()
            if self.live_intel is not None and hasattr(self.live_intel, "get_summary")
            else self.db.get_live_intelligence_summary()
        )
        summary["top_open_diagnoses"] = self.db.list_autonomous_diagnoses(status="open", limit=limit)
        return summary

    def write_knowledge_report(
        self,
        *,
        report_path: Optional[str | Path] = None,
        equipment: Optional[Any] = None,
        bosses: Optional[Any] = None,
    ) -> Path:
        target = Path(report_path) if report_path is not None else self.knowledge_report_path
        target.parent.mkdir(parents=True, exist_ok=True)
        text = self.build_knowledge_report_text(equipment=equipment, bosses=bosses)
        target.write_text(text, encoding="utf-8")
        return target

    def write_watchdog_report(
        self,
        reason: str,
        details: str,
        *,
        report_path: Optional[str | Path] = None,
    ) -> Path:
        target = Path(report_path) if report_path is not None else self.watchdog_report_path
        target.parent.mkdir(parents=True, exist_ok=True)
        ts = datetime.now(timezone.utc).isoformat()
        body = (
            "=== Dawn of Demise Bot — Watchdog Alert Report ===\n"
            f"Timestamp: {ts}\n"
            f"Reason: {reason}\n"
            f"Details: {details}\n\n"
            + self.build_progress_report_text(task="WATCHDOG_PAUSED", reason=reason)
        )
        target.write_text(body, encoding="utf-8")
        return target
