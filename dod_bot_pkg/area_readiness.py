"""Per-area readiness gates for world mapping & continuous leveling (Python 3.10+ stdlib only).

Evaluates 4 explicit readiness gates before entering/mapping an area:
1. safe        - area level, catalog Mobiles rating, room flags, alignment rules, deaths/overrides
2. equipped_ok - wielded weapon, core armor slots for area level, equipped gear score
3. heals_ok    - unlocked heal spells + mana OR identified heal consumables (+ recall for Lv >= 10)
4. resources_ok- HP >= 70%, MV >= 25, and blood points safely above fatal-0 buffer

Also evaluates whether resources support >= 2 safe pulls while leveling, and picks
the closest reachable unexplored frontier in a ready area.
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

from dod_bot_pkg.db import BotDatabase
from dod_bot_pkg.mapper import find_shortest_path

BP_CLASSES = ("vampire", "demon")
OOC_HEAL_SPELLS: tuple[tuple[str, int], ...] = (
    ("restoration", 50),
    ("heal", 35),
    ("cure critical", 20),
    ("cure serious", 15),
    ("cure light", 10),
)
CORE_ARMOR_SLOTS = frozenset(
    {"body", "torso", "head", "legs", "feet", "hands", "arms", "shield", "about"}
)
RATING_RANK_WORDS: dict[str, int] = {
    "very easy": 1,
    "easy": 2,
    "medium": 3,
    "moderate": 3,
    "average": 3,
    "fair": 3,
    "challenging": 4,
    "hard": 5,
    "difficult": 5,
    "very hard": 6,
    "extreme": 7,
    "deadly": 7,
    "impossible": 8,
}


@dataclass
class AreaReadinessReport:
    area_name: str
    safe: bool
    equipped_ok: bool
    heals_ok: bool
    resources_ok: bool
    ready: bool
    reasons: list[str] = field(default_factory=list)
    recommended_action: str = "proceed"
    details: dict[str, Any] = field(default_factory=dict)


class AreaReadinessManager:
    """Evaluates area safety, gear/heal/resource readiness, and frontier routing."""

    def __init__(
        self,
        db: BotDatabase,
        *,
        equipment: Optional[Any] = None,
        survival: Optional[Any] = None,
        bosses: Optional[Any] = None,
        blood: Optional[Any] = None,
        supplies: Optional[Any] = None,
        ankheg_min_level: int = 25,
        bp_safety_buffer: int = 15,
        wall_clock: Optional[Callable[[], float]] = None,
    ) -> None:
        self.db = db
        self.equipment = equipment
        self.survival = survival
        self.bosses = bosses
        self.blood = blood
        self.supplies = supplies
        self.ankheg_min_level = int(ankheg_min_level)
        self.bp_safety_buffer = int(bp_safety_buffer)
        self._wall_clock = wall_clock

    def _now_utc(self) -> float:
        if self._wall_clock is not None:
            return float(self._wall_clock())
        return time.time()

    def _uses_blood_points(self, state: dict[str, Any]) -> bool:
        if self.survival is not None and hasattr(self.survival, "uses_blood_points"):
            return bool(self.survival.uses_blood_points())
        if (state.get("resource_type") or "").lower() == "bp":
            return True
        cls = (state.get("class_name") or "").lower()
        race = (state.get("race") or "").lower()
        return cls in BP_CLASSES or race in BP_CLASSES

    def _get_area_row(self, area_name: str) -> Optional[dict[str, Any]]:
        row = self.db.conn.execute(
            "SELECT * FROM areas WHERE LOWER(name) = LOWER(?) LIMIT 1",
            (area_name.strip(),),
        ).fetchone()
        return dict(row) if row else None

    def _get_area_ladder_row(self, area_name: str) -> Optional[dict[str, Any]]:
        row = self.db.conn.execute(
            "SELECT * FROM area_ladder WHERE LOWER(area) = LOWER(?) LIMIT 1",
            (area_name.strip(),),
        ).fetchone()
        return dict(row) if row else None

    @staticmethod
    def _parse_rating_rank(value: Optional[str]) -> Optional[int]:
        if not value:
            return None
        s = str(value).strip().lower()
        m_num = re.search(r"(\d+)\s*/\s*\d+", s)
        if m_num:
            return int(m_num.group(1))
        for word, rank in sorted(RATING_RANK_WORDS.items(), key=lambda kv: -len(kv[0])):
            if word in s:
                return rank
        m_int = re.fullmatch(r"\d+", s)
        if m_int:
            return int(s)
        return None

    def _available_heal_spell_casts(
        self, state: dict[str, Any]
    ) -> tuple[int, Optional[str]]:
        if self._uses_blood_points(state):
            return 0, None
        cls = state.get("class_name")
        if not cls:
            return 0, None
        lvl = int(state.get("level") or 1)
        res_cur = state.get("resource_cur")
        best_casts = 0
        best_spell: Optional[str] = None
        for sp_name, mana_cost in OOC_HEAL_SPELLS:
            if not self.db.character_has_unlocked_skill(cls, sp_name, lvl):
                continue
            if res_cur is None:
                casts = 2
            else:
                casts = max(0, int(res_cur) // mana_cost)
            if casts > best_casts:
                best_casts = casts
                best_spell = sp_name
        return best_casts, best_spell

    def _identified_heal_potion_uses(self) -> int:
        rows = self.db.get_consumables(identified_only=True)
        total_uses = 0
        for r in rows:
            role = str(r.get("role") or "").lower()
            kind = str(r.get("kind") or "").lower()
            eff = str(r.get("effect_text") or "").lower()
            name = str(r.get("item_name") or "").lower()
            is_heal = (
                role in ("heal", "healing", "potion", "cure")
                or kind in ("heal", "healing", "cure")
                or any(tok in eff for tok in ("heal", "cure critical", "cure serious", "cure light", "restoration", "hit point"))
                or any(tok in name for tok in ("healing", "cure critical", "cure serious", "cure light"))
            )
            if is_heal:
                total_uses += int(r.get("count") or 0) * max(1, int(r.get("uses") or 1))
        return total_uses

    def _has_recall_capability(self, state: dict[str, Any]) -> bool:
        cls = state.get("class_name")
        lvl = int(state.get("level") or 1)
        if cls and not self._uses_blood_points(state):
            if self.db.character_has_unlocked_skill(cls, "word of recall", lvl):
                res_cur = state.get("resource_cur")
                if res_cur is None or int(res_cur) >= 5:
                    return True
        for r in self.db.get_consumables(identified_only=True):
            role = str(r.get("role") or "").lower()
            kind = str(r.get("kind") or "").lower()
            eff = str(r.get("effect_text") or "").lower()
            name = str(r.get("item_name") or "").lower()
            if (
                role == "recall"
                or kind == "recall"
                or "word of recall" in eff
                or "recall" in eff
                or "recall" in name
            ):
                return True
        return False

    def _score_equipped_gear(self, equipped: list[dict[str, Any]]) -> float:
        total = 0.0
        for eq in equipped:
            item_key = eq.get("item_key")
            if item_key:
                row = self.db.conn.execute(
                    "SELECT * FROM items WHERE item_key = ?", (item_key,)
                ).fetchone()
                if row:
                    item_dict = dict(row)
                    stats = self.db.conn.execute(
                        "SELECT stat_label, stat_value FROM item_stats WHERE item_key = ?",
                        (item_key,),
                    ).fetchall()
                    item_dict["stats"] = [(s["stat_label"], s["stat_value"]) for s in stats]
                    if self.equipment is not None and hasattr(self.equipment, "score_item"):
                        ev = self.equipment.score_item(item_dict)
                        total += float(ev.score if hasattr(ev, "score") else ev)
                        continue
                    total += float(item_dict.get("level") or 1) * 2.0 + float(len(stats)) * 2.5
                    continue
            total += float(eq.get("item_level") or 1) * 2.0
        return round(total, 2)

    def evaluate_area_for_mapping(self, area_name: str) -> AreaReadinessReport:
        """Evaluate whether `area_name` is safe, equipped, heal-ready, and resource-ready to map."""
        area = (area_name or "Unknown Area").strip()
        st = self.db.get_character_state()
        char_level = int(st["level"]) if st.get("level") is not None else 1
        reasons: list[str] = []

        area_row = self._get_area_row(area)
        ladder_row = self._get_area_ladder_row(area)
        rec_min = area_row.get("rec_min_level") if area_row else None
        avg_lvl = area_row.get("avg_mob_level") if area_row else None
        ladder_min = ladder_row.get("min_level") if ladder_row else None

        # ---------------- Gate 1: safe ----------------
        safe = True
        if rec_min is not None and int(rec_min) > char_level + 2:
            safe = False
            reasons.append(f"area_rec_min_too_high:{rec_min}>{char_level + 2}")
        if avg_lvl is not None and int(avg_lvl) > char_level + 2:
            safe = False
            reasons.append(f"area_avg_mob_too_high:{avg_lvl}>{char_level + 2}")
        if ladder_min is not None and int(ladder_min) > char_level + 2:
            safe = False
            reasons.append(f"area_ladder_min_too_high:{ladder_min}>{char_level + 2}")

        if "ankheg" in area.lower() and char_level < self.ankheg_min_level:
            safe = False
            reasons.append(f"ankheg_level_gate:{char_level}<{self.ankheg_min_level}")

        cat_rows = self.db.conn.execute(
            """
            SELECT title, keyword, mobiles_rating, suggested_level, linked_areas_json
            FROM quest_catalog
            """
        ).fetchall()
        mob_cap = 3 if char_level < 10 else (5 if char_level < 25 else 6)
        area_low = area.lower()
        for cr in cat_rows:
            title_l = str(cr["title"] or "").lower()
            kw_l = str(cr["keyword"] or "").lower()
            linked_areas: list[str] = []
            try:
                raw_la = json.loads(cr["linked_areas_json"] or "[]")
                if isinstance(raw_la, list):
                    linked_areas = [str(x).lower() for x in raw_la]
            except Exception:
                linked_areas = []
            if area_low not in (title_l, kw_l) and area_low not in linked_areas:
                continue
            rank = self._parse_rating_rank(cr["mobiles_rating"])
            if rank is not None and rank > mob_cap:
                safe = False
                reasons.append(f"catalog_mobiles_too_hard:{cr['mobiles_rating']}>{mob_cap}")

        room_stats = self.db.conn.execute(
            """
            SELECT COUNT(*) AS total,
                   SUM(CASE WHEN dangerous = 1 THEN 1 ELSE 0 END) AS dang_cnt,
                   SUM(CASE WHEN aggro_on_entry = 1 THEN 1 ELSE 0 END) AS aggro_cnt
            FROM rooms
            WHERE LOWER(area) = LOWER(?)
            """,
            (area,),
        ).fetchone()
        total_rooms = int(room_stats["total"] or 0) if room_stats else 0
        dang_rooms = int(room_stats["dang_cnt"] or 0) if room_stats else 0
        aggro_rooms = int(room_stats["aggro_cnt"] or 0) if room_stats else 0
        if total_rooms > 0 and dang_rooms >= total_rooms:
            safe = False
            reasons.append(f"all_rooms_marked_dangerous:{dang_rooms}/{total_rooms}")

        align = st.get("alignment")
        if align is not None:
            ar_rows = self.db.conn.execute(
                """
                SELECT min_align, max_align, notes FROM alignment_rules
                WHERE scope_type = 'area' AND LOWER(scope_name) = LOWER(?)
                """,
                (area,),
            ).fetchall()
            for ar in ar_rows:
                lo, hi = ar["min_align"], ar["max_align"]
                if lo is not None and int(align) < int(lo):
                    safe = False
                    reasons.append(f"alignment_too_low:{align}<{lo}")
                if hi is not None and int(align) > int(hi):
                    safe = False
                    reasons.append(f"alignment_too_high:{align}>{hi}")

        for scope_candidate in (f"area:{area}", area):
            ov = self.db.get_tactical_override(scope_candidate)
            if ov and ov.get("notes") and any(
                tok in str(ov["notes"]).lower() for tok in ("avoid", "unsafe", "forbidden")
            ):
                safe = False
                reasons.append(f"tactical_override_block:{scope_candidate}")

        recent_deaths = self.db.conn.execute(
            """
            SELECT COUNT(*) AS c FROM death_analyses
            WHERE LOWER(COALESCE(area, '')) = LOWER(?)
              AND COALESCE(level, 1) >= ?
            """,
            (area, max(1, char_level - 1)),
        ).fetchone()
        if recent_deaths and int(recent_deaths["c"] or 0) >= 2:
            safe = False
            reasons.append(f"recent_deaths_in_area:{recent_deaths['c']}")

        # ---------------- Gate 2: equipped_ok ----------------
        eff_area_lvl = int(
            rec_min if rec_min is not None else (avg_lvl if avg_lvl is not None else (ladder_min if ladder_min is not None else 1))
        )
        equipped = self.db.get_equipped_gear()
        equipped_slots = {str(r.get("slot") or "").lower() for r in equipped}
        has_wield = "wield" in equipped_slots
        armor_slots_count = len(equipped_slots & CORE_ARMOR_SLOTS)
        gear_score = self._score_equipped_gear(equipped)

        equipped_ok = True
        if not has_wield:
            equipped_ok = False
            reasons.append("missing_wielded_weapon")
        if eff_area_lvl >= 12 and armor_slots_count < 4:
            equipped_ok = False
            reasons.append(f"insufficient_core_armor:{armor_slots_count}<4")
        elif eff_area_lvl >= 5 and armor_slots_count < 2:
            equipped_ok = False
            reasons.append(f"insufficient_core_armor:{armor_slots_count}<2")

        item_stats_cnt = self.db.get_item_stats_count()
        if eff_area_lvl >= 5 and item_stats_cnt >= 10:
            expected_score = float((eff_area_lvl - 2) * 3)
            if gear_score < expected_score:
                equipped_ok = False
                reasons.append(f"low_gear_score:{gear_score:.1f}<{expected_score:.1f}")

        # ---------------- Gate 3: heals_ok ----------------
        req_heals = 4 if (eff_area_lvl >= 15 or aggro_rooms > 0) else 2
        spell_casts, best_heal_spell = self._available_heal_spell_casts(st)
        potion_uses = self._identified_heal_potion_uses()
        total_heals = spell_casts + potion_uses
        heals_ok = total_heals >= req_heals
        if not heals_ok:
            reasons.append(f"insufficient_heals:{total_heals}<{req_heals}")

        has_recall = True
        if eff_area_lvl >= 10:
            has_recall = self._has_recall_capability(st)
            if not has_recall:
                heals_ok = False
                reasons.append("missing_recall_for_lv10_plus_area")

        # ---------------- Gate 4: resources_ok ----------------
        resources_ok = True
        hp_cur = st.get("hp_cur")
        hp_max = st.get("hp_max")
        mv_cur = st.get("mv_cur")
        res_cur = st.get("resource_cur")
        res_max = st.get("resource_max")
        uses_bp = self._uses_blood_points(st)

        low_bp = False
        low_hp = False
        if hp_cur is not None and hp_max and int(hp_max) > 0:
            if (int(hp_cur) / int(hp_max)) < 0.70:
                resources_ok = False
                low_hp = True
                reasons.append(f"low_hp:{hp_cur}/{hp_max}")
        if mv_cur is not None and int(mv_cur) < 25:
            resources_ok = False
            reasons.append(f"low_mv:{mv_cur}<25")
        if uses_bp and res_cur is not None:
            bp_floor = self.bp_safety_buffer + 10
            if res_max and int(res_max) > 0:
                bp_floor = max(bp_floor, int(int(res_max) * 0.40))
            if int(res_cur) <= bp_floor:
                resources_ok = False
                low_bp = True
                reasons.append(f"low_bp:{res_cur}<={bp_floor}")

        ready = safe and equipped_ok and heals_ok and resources_ok
        if not safe:
            action = "avoid_unsafe"
        elif not equipped_ok:
            action = "gear_up"
        elif not heals_ok:
            action = "restock_heals"
        elif not resources_ok:
            if low_bp:
                action = "refill_bp"
            elif low_hp and spell_casts > 0 and not uses_bp:
                action = "cast_heal"
            else:
                action = "rest"
        else:
            action = "proceed"

        return AreaReadinessReport(
            area_name=area,
            safe=safe,
            equipped_ok=equipped_ok,
            heals_ok=heals_ok,
            resources_ok=resources_ok,
            ready=ready,
            reasons=reasons,
            recommended_action=action,
            details={
                "char_level": char_level,
                "area_level": eff_area_lvl,
                "has_wield": has_wield,
                "armor_slots_count": armor_slots_count,
                "gear_score": gear_score,
                "spell_casts": spell_casts,
                "best_heal_spell": best_heal_spell,
                "potion_uses": potion_uses,
                "required_heals": req_heals,
                "has_recall": has_recall,
            },
        )

    def evaluate_resources_to_continue_leveling(
        self,
        area_name: Optional[str] = None,
        target_mob: Optional[str] = None,
    ) -> dict[str, Any]:
        """Verify HP, mana/psi/bp, MV, and heals cover >= 2 safe pulls using Phase 2C encounters (legacy fallback)."""
        st = self.db.get_character_state()
        hp_cur = int(st.get("hp_cur") or 0) if st.get("hp_cur") is not None else None
        hp_max = int(st.get("hp_max") or 0) if st.get("hp_max") is not None else None
        mv_cur = int(st.get("mv_cur") or 0) if st.get("mv_cur") is not None else None
        res_cur = int(st.get("resource_cur") or 0) if st.get("resource_cur") is not None else None
        res_type = str(st.get("resource_type") or "").lower()
        uses_bp = self._uses_blood_points(st)

        valid_outcomes = ("victory", "win", "flee", "fled", "recalled", "death")
        enc_rows: list[dict[str, Any]] = []
        if target_mob:
            enc_rows = [
                r
                for r in self.db.get_mob_encounters(target_mob.strip(), limit=25, include_partial=True)
                if str(r.get("outcome") or "").strip().lower() in valid_outcomes
            ]
        if not enc_rows and area_name:
            enc_rows = [
                dict(r)
                for r in self.db.conn.execute(
                    """
                    SELECT * FROM mob_encounters
                    WHERE LOWER(COALESCE(area, '')) = LOWER(?)
                      AND LOWER(outcome) IN ('victory', 'win', 'flee', 'fled', 'recalled', 'death')
                    ORDER BY utc_epoch DESC, id DESC LIMIT 25
                    """,
                    (area_name.strip(),),
                ).fetchall()
            ]

        clean_dmgs: list[float] = []
        legacy_enc_dmgs: list[float] = []
        enc_ress: list[float] = []
        confounded_samples = 0
        has_any_samples = False
        telemetry_source = "none"

        if enc_rows:
            telemetry_source = "phase2c"
            enc_ids = [int(r["id"]) for r in enc_rows if r.get("id") is not None]
            res_by_enc: dict[int, int] = {}
            if enc_ids:
                placeholders = ",".join("?" for _ in enc_ids)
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

            for r in enc_rows[:20]:
                mc = r.get("measurement_confidence")
                if mc is not None and str(mc).strip() != "":
                    mc_str = str(mc).strip().lower()
                    if mc_str in ("clean", "partial") and r.get("clean_damage_taken") is not None:
                        clean_dmgs.append(max(0.0, float(r["clean_damage_taken"])))
                    elif mc_str in ("confounded", "unmeasured"):
                        confounded_samples += 1
                elif int(r.get("confounded_rounds_count") or 0) == 0 and r.get("damage_taken") is not None:
                    legacy_enc_dmgs.append(max(0.0, float(r["damage_taken"])))
                else:
                    confounded_samples += 1
                eid = int(r["id"]) if r.get("id") is not None else None
                if eid is not None and eid in res_by_enc:
                    enc_ress.append(max(0.0, float(res_by_enc[eid])))

            dmgs = clean_dmgs if clean_dmgs else (legacy_enc_dmgs if confounded_samples == 0 else [])
            if not enc_ress:
                # Optional resource fallback from matching combat_logs only for resource estimation
                clog_res_rows = []
                if target_mob:
                    clog_res_rows = self.db.conn.execute(
                        "SELECT resource_used FROM combat_logs WHERE LOWER(mob_name) = LOWER(?) ORDER BY id DESC LIMIT 20",
                        (target_mob.strip(),),
                    ).fetchall()
                elif area_name:
                    clog_res_rows = self.db.conn.execute(
                        "SELECT resource_used FROM combat_logs WHERE LOWER(COALESCE(area, '')) = LOWER(?) ORDER BY id DESC LIMIT 20",
                        (area_name.strip(),),
                    ).fetchall()
                enc_ress = [max(0.0, float(rr["resource_used"] or 0)) for rr in clog_res_rows]
            ress = enc_ress
            has_any_samples = bool(dmgs)
            clean_damage_samples = len(dmgs)
        else:
            rows: list[Any] = []
            if target_mob:
                rows = self.db.conn.execute(
                    """
                    SELECT damage_taken, resource_used FROM combat_logs
                    WHERE LOWER(mob_name) = LOWER(?) AND result IN ('victory', 'win', 'flee', 'fled', 'recalled', 'death')
                    ORDER BY id DESC LIMIT 20
                    """,
                    (target_mob.strip(),),
                ).fetchall()
            if not rows and area_name:
                rows = self.db.conn.execute(
                    """
                    SELECT damage_taken, resource_used FROM combat_logs
                    WHERE LOWER(COALESCE(area, '')) = LOWER(?) AND result IN ('victory', 'win', 'flee', 'fled', 'recalled', 'death')
                    ORDER BY id DESC LIMIT 20
                    """,
                    (area_name.strip(),),
                ).fetchall()
            dmgs = [max(0.0, float(r["damage_taken"] or 0)) for r in rows]
            ress = [max(0.0, float(r["resource_used"] or 0)) for r in rows]
            has_any_samples = bool(rows)
            clean_damage_samples = len(rows)
            if rows:
                telemetry_source = "legacy_combat_logs"

        hp_max_known = bool(hp_max is not None and hp_max > 0)
        if has_any_samples:
            avg_dmg = sum(dmgs) / len(dmgs)
            max_dmg = int(max(dmgs))
            avg_res = (sum(ress) / len(ress)) if ress else 0.0
        elif hp_max_known and hp_max is not None:
            avg_dmg = max(8.0, hp_max * 0.18)
            max_dmg = max(12, int(round(avg_dmg * 1.5)))
            avg_res = (sum(ress) / len(ress)) if ress else (12.0 if res_cur is not None else 0.0)
        else:
            # hp_max is unknown and no clean combat telemetry exists: treat current HP as healthy until score/logs populate it
            avg_dmg = 0.0
            max_dmg = 0
            avg_res = (sum(ress) / len(ress)) if ress else 0.0

        req_full_hp = False
        for scope in (target_mob, f"area:{area_name}" if area_name else None, area_name):
            if not scope:
                continue
            ov = self.db.get_tactical_override(scope)
            if ov and int(ov.get("require_full_hp_before_pull") or 0) == 1:
                req_full_hp = True
                break

        if has_any_samples or hp_max_known:
            two_pull_hp = max(int(max_dmg * 2), int(round(avg_dmg * 2.5)), 1)
        else:
            two_pull_hp = hp_cur if (hp_cur is not None and hp_cur > 0) else 1

        if hp_max_known and hp_max is not None:
            needed_hp = hp_max if req_full_hp else min(hp_max, two_pull_hp)
        else:
            needed_hp = two_pull_hp

        reasons: list[str] = []
        low_hp = False
        low_bp = False
        low_res = False
        low_mv = False
        low_heals = False

        if hp_cur is not None and (hp_max_known or (has_any_samples and max_dmg > 0)):
            if hp_cur <= max_dmg and (not hp_max_known or hp_cur < int(hp_max or 0)):
                low_hp = True
                reasons.append(f"hp_below_single_burst:{hp_cur}<={max_dmg}")
            elif hp_cur < needed_hp:
                low_hp = True
                reasons.append(f"hp_below_two_pulls:{hp_cur}<{needed_hp}")

        if mv_cur is not None and mv_cur < 15:
            low_mv = True
            reasons.append(f"low_mv:{mv_cur}<15")

        if res_cur is not None:
            if uses_bp:
                bp_need = self.bp_safety_buffer + max(10, int(round(avg_res * 2)))
                if res_cur <= bp_need:
                    low_bp = True
                    reasons.append(f"low_bp:{res_cur}<={bp_need}")
            elif res_type in ("m", "mana", "psi") and avg_res > 0:
                res_need = int(round(avg_res * 2))
                if res_cur < res_need:
                    low_res = True
                    reasons.append(f"low_{res_type}:{res_cur}<{res_need}")

        spell_casts, _ = self._available_heal_spell_casts(st)
        potion_uses = self._identified_heal_potion_uses()
        if (spell_casts + potion_uses) < 1 and hp_cur is not None and hp_max and hp_cur < hp_max:
            low_heals = True
            reasons.append("no_heal_reserve")

        can_continue = not (low_hp or low_bp or low_res or low_mv or low_heals)
        if can_continue:
            action = "continue"
        elif low_bp:
            action = "refill_bp"
        elif low_hp and spell_casts > 0 and not uses_bp and not low_res:
            action = "cast_heal"
        elif low_heals and potion_uses == 0 and spell_casts == 0:
            action = "restock_heals"
        else:
            action = "rest"

        return {
            "continue": can_continue,
            "ready": can_continue,
            "recommended_action": action,
            "avg_dmg": round(avg_dmg, 2),
            "max_dmg": int(max_dmg),
            "avg_res": round(avg_res, 2),
            "needed_hp": int(needed_hp),
            "spell_casts": spell_casts,
            "potion_uses": potion_uses,
            "reasons": reasons,
            "telemetry_source": telemetry_source,
            "clean_damage_samples": clean_damage_samples,
            "confounded_samples": confounded_samples,
        }

    def pick_next_area_frontier(
        self,
        from_room_key: Optional[str] = None,
        *,
        room_safety_fn: Optional[Any] = None,
        max_safe_level: Optional[int] = None,
    ) -> Optional[dict[str, Any]]:
        """Pick the closest reachable unexplored frontier whose area passes evaluate_area_for_mapping()."""
        st = self.db.get_character_state()
        start_key = from_room_key or st.get("room_key")
        if not start_key:
            return None

        if max_safe_level is None and st.get("level") is not None:
            max_safe_level = int(st["level"]) + 2

        eff_now = self._now_utc()
        frontiers = self.db.get_unexplored_frontiers(
            now_utc=eff_now, include_reprobable=True
        )
        if not frontiers:
            return None

        char_lvl = int(st["level"]) if st.get("level") is not None else None
        area_reports: dict[str, AreaReadinessReport] = {}
        best: Optional[dict[str, Any]] = None

        for fr in frontiers:
            area = str(fr.get("area") or "Unknown Area")
            if area not in area_reports:
                area_reports[area] = self.evaluate_area_for_mapping(area)
            rep = area_reports[area]
            if not rep.ready:
                continue

            rk = str(fr["room_key"])
            if (
                str(fr.get("direction") or "").lower() == "east"
                and self.db.is_yigos_room(rk)
                and (char_lvl is None or char_lvl < self.ankheg_min_level)
            ):
                continue

            if rk == start_key:
                return {
                    "room_key": rk,
                    "area": area,
                    "direction": fr["direction"],
                    "title": fr.get("title"),
                    "path": [],
                    "path_len": 0,
                    "readiness_report": rep,
                }

            path = find_shortest_path(
                self.db,
                start_key,
                rk,
                max_safe_level=max_safe_level,
                avoid_dangerous=True,
                room_safety_fn=room_safety_fn,
                char_level=char_lvl,
                ankheg_min_level=self.ankheg_min_level,
                now_utc=eff_now,
            )
            if path is None:
                continue
            if best is None or len(path) < best["path_len"]:
                best = {
                    "room_key": rk,
                    "area": area,
                    "direction": fr["direction"],
                    "title": fr.get("title"),
                    "path": path,
                    "path_len": len(path),
                    "readiness_report": rep,
                }
        return best
