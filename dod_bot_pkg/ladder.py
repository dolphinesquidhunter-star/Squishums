"""Area Ladder, Roaming Aggro & Knat Survey Engine (Python 3.10+ stdlib only).

Part 1 — Area Ladder & Roaming Aggressive Mobs:
- Seeds `area_ladder` with user estimates (Hobgoblin Keep 1..12, Knat 1..15 hub,
  Tropical Forest ~8..16, Towers Pendant ~12..22) and configurable `leave_keep_level`.
- Selects next area by level window and penalized XP/hr, leaving Keep when XP/hr
  falls below the next area's estimate or level passes `leave_keep_level`.
- Seeds `roaming_aggro` with "lemmings", learns any mob that attacks within one
  round of appearing, refuses to engage, and retreats via safe exit or `recall`
  (never calling `flee` when flee direction is random).

Part 2 — Knat Survey, Guard Safety & Gold-Floored Shopping:
- Walks Knat street rooms over verified paths recording shops (with Charisma at
  price capture), quest clerk, blacksmith, Nestor, Theodore Dobbins (mobile), bank,
  trainer, and guards (`look <guard>` saved with source="Knat guard").
- Stops immediately if HP drops, a hostile appears, or a corpse timer runs.
- Blocks guard hunting by default (`allow_guard_hunting = False`), requiring
  `help laws` and guard help to be read & reported before enabling.
- Shops within `gold_floor` in strict priority: heal scrolls -> Book of the lands
  -> food & water -> `best_known_loadout` upgrades, capping refused purchases at 3.
- Writes `docs/knat_report.txt`.
"""

from __future__ import annotations

import json
import logging
import re
import time
from pathlib import Path
from typing import Any, Callable, Optional

from dod_bot_pkg.command_gate import CommandGate, FailedActionError
from dod_bot_pkg.config import BotConfig
from dod_bot_pkg.db import BotDatabase, utc_now_iso
from dod_bot_pkg.mapper import STANDARD_DIRS, detect_quest_clerk_info, find_shortest_path, normalize_area_name
from dod_bot_pkg.parser import IN_BANK_RE, strip_ansi
from dod_bot_pkg.supplies import normalize_currency_to_copper, response_confirms_item_handoff

logger = logging.getLogger("dod_ladder")

SEEDED_AREA_LADDER: tuple[dict[str, Any], ...] = (
    {
        "area": "Hobgoblin Keep",
        "min_level": 1,
        "max_level": 12,
        "hub": "Knat",
        "source": "user_seed",
        "verified": False,
        "route_hint": None,
        "notes": "Starter Keep; a level 25 character graduated it long ago.",
        "est_xp_per_hour": 1200.0,
    },
    {
        "area": "Knat",
        "min_level": 1,
        "max_level": 15,
        "hub": "Knat",
        "source": "user_seed",
        "verified": False,
        "route_hint": None,
        "notes": "First town outside Keep; shops, guards, Nestor, bank, clerk, trainer.",
        "est_xp_per_hour": 0.0,
    },
    {
        "area": "Tropical Forest",
        "min_level": 8,
        "max_level": 16,
        "hub": "Knat",
        "source": "user_seed",
        "verified": False,
        "route_hint": "ne, u, w, w, w, sw, w, n, n, ne",
        "notes": "Hint from recall point 1: ne, u, w, w, w, sw, w, n, n, ne (green text on entry, confirm by room text).",
        "est_xp_per_hour": 2400.0,
    },
    {
        "area": "Towers Pendant",
        "min_level": 12,
        "max_level": 22,
        "hub": "Knat",
        "source": "user_seed",
        "verified": False,
        "route_hint": None,
        "notes": "Estimated around level 12+.",
        "est_xp_per_hour": 3600.0,
    },
)

SEEDED_ROAMING_AGGRO: tuple[dict[str, str], ...] = (
    {
        "mob_pattern": "lemmings",
        "mob_name": "a hoard of lemmings",
        "source": "user_seed",
        "notes": "Aggressive roaming mob; wanders across rooms like Ankheg; do not engage or random-flee.",
    },
)

GUARD_MOB_RE = re.compile(
    r"\b(?:knat\s+guard|cityguard|town\s+guard|guard|watchman|constable|militia|captain\s+of\s+the\s+watch)\b",
    re.IGNORECASE,
)
BLACKSMITH_RE = re.compile(r"\b(?:blacksmith|smithy|forge|armourer|armorer|weaponsmith|smith)\b", re.IGNORECASE)
BLACKSMITH_REPAIR_CONFIRM_RE = re.compile(
    r"\b(?:repairs?\s+(?:(?:all\s+of\s+)?your|the|a|an)\b|mends?\s+(?:(?:all\s+of\s+)?your|the|a|an)\b|"
    r"fixes?\s+(?:your|the|a|an)\b|(?:you|he|she)\s+(?:repair|repairs|mend|mends|fix|fixes)\s+(?:your|the|a|an)\b|"
    r"good as new|fully repaired|successfully repaired|restored to (?:good|full|working) condition)\b",
    re.IGNORECASE,
)
BANK_RE = re.compile(r"\b(?:bank|banker|vault|teller|money\s+changer)\b", re.IGNORECASE)
TRAINER_RE = re.compile(r"\b(?:trainer|guildmaster|guild\s+master|instructor|master\s+of)\b", re.IGNORECASE)
THEODORE_RE = re.compile(r"\btheodore\s+dobbins\b", re.IGNORECASE)
NESTOR_RE = re.compile(r"\bnestor\b", re.IGNORECASE)
SHOP_HINT_RE = re.compile(
    r"\b(?:shop|store|shopkeeper|merchant|grocer|apothecary|armory|armoury|emporium|bakery|"
    r"blacksmith|weaponsmith|weapon\s+smith|smithy|forge|smith|nestor|healer|herbalist|"
    r"provisioner|weapon\s*shop|magic\s*shop|general\s*goods)\b",
    re.IGNORECASE,
)
HEAL_ITEM_RE = re.compile(r"\b(?:wehesl|heal(?:ing)?|cure\s+(?:light|serious|critical))\b", re.IGNORECASE)
FOOD_ITEM_RE = re.compile(r"\b(?:bread|ration|pie|meat|steak|apple|cheese|biscuit|jerky|food)\b", re.IGNORECASE)
WATER_ITEM_RE = re.compile(r"\b(?:waterskin|water\s+skin|flask|canteen|skin\s+of\s+water|water)\b", re.IGNORECASE)


def _normalize_roaming_pattern(mob_name: str) -> str:
    low = strip_ansi(mob_name).strip().lower()
    low = re.sub(r"^(?:a|an|the|some)\s+", "", low)
    if "lemming" in low:
        return "lemmings"
    return low.strip(" .,!?:;'\"")


def plan_coin_conversion(
    platinum: int = 0,
    gold: int = 0,
    silver: int = 0,
    copper: int = 0,
    *,
    electrum: int = 0,
    min_keep_silver: int = 10,
    min_keep_copper: int = 50,
    gold_to_platinum_threshold: int = 100,
) -> dict[str, Any]:
    """Plan upward coin conversions (copper=1, silver=10, electrum=50, gold=100, platinum=500 / 5 gp)."""
    p = max(0, int(platinum))
    e = max(0, int(electrum))
    g = max(0, int(gold))
    s = max(0, int(silver))
    c = max(0, int(copper))
    before_total = p * 500 + g * 100 + e * 50 + s * 10 + c
    steps: list[dict[str, Any]] = []

    excess_c = c - max(0, int(min_keep_copper))
    if excess_c >= 10:
        to_silver = excess_c // 10
        spent_c = to_silver * 10
        c -= spent_c
        s += to_silver
        steps.append({"from": "copper", "to": "silver", "spent": spent_c, "gained": to_silver, "command": f"exchange {spent_c} copper silver"})

    excess_s = s - max(0, int(min_keep_silver))
    if excess_s >= 10:
        to_gold = excess_s // 10
        spent_s = to_gold * 10
        s -= spent_s
        g += to_gold
        steps.append({"from": "silver", "to": "gold", "spent": spent_s, "gained": to_gold, "command": f"exchange {spent_s} silver gold"})

    if e >= 2:
        to_gold_from_e = e // 2
        spent_e = to_gold_from_e * 2
        e -= spent_e
        g += to_gold_from_e
        steps.append({"from": "electrum", "to": "gold", "spent": spent_e, "gained": to_gold_from_e, "command": f"exchange {spent_e} electrum gold"})

    excess_g = g - max(5, int(gold_to_platinum_threshold))
    if excess_g >= 5:
        to_plat = excess_g // 5
        spent_g = to_plat * 5
        g -= spent_g
        p += to_plat
        steps.append({"from": "gold", "to": "platinum", "spent": spent_g, "gained": to_plat, "command": f"exchange {spent_g} gold platinum"})

    after_total = p * 500 + g * 100 + e * 50 + s * 10 + c
    after_dict: dict[str, int] = {"platinum": p, "gold": g, "silver": s, "copper": c}
    if e > 0 or electrum > 0:
        after_dict["electrum"] = e
    return {
        "steps": steps,
        "needed": bool(steps),
        "after": after_dict,
        "total_copper": after_total,
        "conserves_value": (before_total == after_total),
    }


class AreaLadderManager:
    """Manages area progression ladder, hint-verified routing, and roaming aggro defense."""

    def __init__(
        self,
        db: BotDatabase,
        gate: CommandGate,
        *,
        config: Optional[BotConfig] = None,
        clock: Optional[Callable[[], float]] = None,
        auto_seed: bool = True,
        knowledge: Optional[Any] = None,
        world_intel: Optional[Any] = None,
    ) -> None:
        self.db = db
        self.gate = gate
        self.config = config or BotConfig()
        self._clock = clock or time.monotonic
        self.knowledge = knowledge
        self.world_intel = world_intel
        self._recent_appearances: dict[str, dict[str, Any]] = {}
        if auto_seed:
            self.seed_defaults()

    def sync_area_ladder_from_world_knowledge(self, *, max_target_level: int = 100) -> int:
        """Populate/extend area_ladder across Lv 1..100 using persisted areas & world knowledge."""
        existing_rows = {r["area"].strip().lower(): r for r in self.db.get_area_ladder()}
        candidates: dict[str, dict[str, Any]] = {}
        quest_names_low: set[str] = {
            str(qe.get("name") or "").strip().lower()
            for qe in self.db.get_world_knowledge_entries(category="quest", limit=400)
            if str(qe.get("name") or "").strip()
        }

        for row in self.db.conn.execute(
            "SELECT name, rec_min_level, rec_max_level, avg_mob_level FROM areas"
        ).fetchall():
            name = normalize_area_name(str(row["name"] or "").strip())
            if not name:
                continue
            mn = row["rec_min_level"]
            mx = row["rec_max_level"]
            if mn is None and mx is None:
                continue
            lo = max(1, int(mn if mn is not None else 1))
            hi = min(max(lo, int(mx if mx is not None else lo + 10)), 115)
            candidates[name.lower()] = {
                "area": name,
                "min_level": lo,
                "max_level": hi,
                "avg_mob_level": row["avg_mob_level"],
                "source": "areas_table",
            }

        for ae in self.db.get_world_knowledge_entries(category="area", limit=400):
            name = normalize_area_name(str(ae.get("name") or "").strip())
            if not name:
                continue
            st = ae.get("structured") or {}
            mn = st.get("min_level")
            mx = st.get("max_level")
            if mn is None and mx is None:
                continue
            lo = max(1, int(mn if mn is not None else 1))
            hi = min(max(lo, int(mx if mx is not None else lo + 10)), 115)
            kl = name.lower()
            if kl not in candidates or ae.get("provenance") == "live_observation":
                candidates[kl] = {
                    "area": name,
                    "min_level": lo,
                    "max_level": hi,
                    "avg_mob_level": candidates.get(kl, {}).get("avg_mob_level"),
                    "source": f"world_intel:{ae.get('provenance') or 'documented'}",
                }

        hub_or_non_hunt_markers = (
            "limbo",
            "arena",
            "void",
            "immortal",
            "guild",
            "clan",
            "cq",
            "unknown",
        )
        added = 0
        for kl, info in candidates.items():
            if kl in existing_rows and str(existing_rows[kl].get("source") or "") == "user_seed":
                continue
            if kl in quest_names_low or kl in ("test", "kill yigos", "quest", "quests") or kl.startswith("kill "):
                continue
            lo = int(info["min_level"])
            hi = int(info["max_level"])
            if "becklineon" in kl:
                lo = max(lo, 35)
                hi = max(hi, 45)
            if lo > max_target_level + 5:
                continue
            # Skip ultra-wide catch-alls (e.g. 0-115 global towns) unless already seeded
            if lo <= 1 and hi >= 90 and kl not in existing_rows:
                continue
            if any(m in kl for m in hub_or_non_hunt_markers) and kl not in existing_rows:
                continue
            mid = (lo + min(hi, max_target_level)) / 2.0
            est_xp = round(max(800.0, 900.0 + mid * 280.0), 1)
            prev = existing_rows.get(kl)
            self.db.upsert_area_ladder(
                area=info["area"],
                min_level=lo,
                max_level=min(max_target_level + 15, hi),
                hub=(prev.get("hub") if prev else "Knat"),
                source=str(info["source"]),
                verified=bool(prev.get("verified")) if prev else ("live_observation" in str(info["source"])),
                route_hint=prev.get("route_hint") if prev else None,
                notes=(prev.get("notes") if prev else f"Auto-synced Lv {lo}-{hi} from {info['source']}"),
                est_xp_per_hour=(float(prev["est_xp_per_hour"]) if (prev and float(prev.get("est_xp_per_hour") or 0) > 0) else est_xp),
            )
            if prev is None:
                added += 1
        return added

    def seed_defaults(self) -> None:
        for row in SEEDED_AREA_LADDER:
            self.db.upsert_area_ladder(
                area=row["area"],
                min_level=row["min_level"],
                max_level=row["max_level"],
                hub=row["hub"],
                source=row["source"],
                verified=row["verified"],
                route_hint=row["route_hint"],
                notes=row["notes"],
                est_xp_per_hour=row["est_xp_per_hour"],
            )
        self.sync_area_ladder_from_world_knowledge(max_target_level=100)
        existing_roaming = {r["mob_pattern"] for r in self.db.get_roaming_aggro()}
        for rm in SEEDED_ROAMING_AGGRO:
            if rm["mob_pattern"] not in existing_roaming:
                self.db.upsert_roaming_aggro(
                    rm["mob_pattern"],
                    rm["mob_name"],
                    source=rm["source"],
                    notes=rm["notes"],
                    increment_incidents=False,
                )

    def get_leave_keep_level(self) -> int:
        override = self.db.get_kv("leave_keep_level")
        if override is not None:
            try:
                return int(override)
            except (TypeError, ValueError):
                pass
        return int(getattr(self.config, "leave_keep_level", 12))

    def set_leave_keep_level(self, level: int) -> None:
        self.db.set_kv("leave_keep_level", int(level))

    def _area_is_all_dangerous(self, area_name: str) -> bool:
        rooms = self.db.conn.execute(
            "SELECT dangerous, aggro_on_entry FROM rooms WHERE LOWER(area) = LOWER(?)",
            (area_name,),
        ).fetchall()
        if not rooms:
            return False
        return all(int(r["dangerous"]) == 1 or int(r["aggro_on_entry"]) == 1 for r in rooms)

    def _measured_xp_per_hour_by_area(self, *, learning: Optional[Any] = None, level: Optional[int] = None) -> dict[str, float]:
        out: dict[str, float] = {}
        if learning is not None and hasattr(learning, "rank_zones_by_xp_per_minute"):
            try:
                ranked = learning.rank_zones_by_xp_per_minute(player_level=level)
                for r in ranked:
                    a_low = str(r.get("area") or "").strip().lower()
                    xp_hr = round(float(r.get("xp_per_minute") or 0.0) * 60.0, 2)
                    if a_low and xp_hr > 0.0:
                        out[a_low] = xp_hr
            except Exception:
                pass
        for z in self.db.get_zone_metrics():
            a_low = str(z.get("area") or "").strip().lower()
            if not a_low or (a_low in out and out[a_low] > 0.0):
                continue
            val = z.get("recent_xp_per_hour")
            if val is None or float(val) <= 0.0:
                val = z.get("xp_per_hour") or 0.0
            out[a_low] = float(val)
        return out

    def evaluate_area_progression(
        self,
        player_state: Optional[dict[str, Any]] = None,
        *,
        learning: Optional[Any] = None,
        area_readiness: Optional[Any] = None,
    ) -> dict[str, Any]:
        """Choose next area by level window + penalized XP/hr, leaving Keep on drop or level pass."""
        self.sync_area_ladder_from_world_knowledge(max_target_level=100)
        st = player_state or self.db.get_character_state()
        level = int(st.get("level") or 1)
        cur_area = str(st.get("room_area") or "").strip()
        cur_low = cur_area.lower()
        leave_keep = self.get_leave_keep_level()

        ladder_rows = self.db.get_area_ladder()
        measured = self._measured_xp_per_hour_by_area(learning=learning, level=level)

        # Offline gear opportunity map from Cartobot + world_knowledge item entries
        gear_opp_by_area: dict[str, int] = {}
        try:
            for ci in self.db.list_cartobot_items():
                an = str(ci.get("area_name") or "").strip().lower()
                if an:
                    gear_opp_by_area[an] = gear_opp_by_area.get(an, 0) + 1
        except Exception:
            pass

        candidates: list[dict[str, Any]] = []
        current_entry: Optional[dict[str, Any]] = None
        for row in ladder_rows:
            a_name = str(row["area"])
            a_low = a_name.lower()
            min_l = int(row.get("min_level") or 1)
            max_l = int(row.get("max_level") or 100)
            if a_low == "hobgoblin keep":
                max_l = min(max_l, leave_keep) if leave_keep < max_l else leave_keep
            est_xp = float(row.get("est_xp_per_hour") or 0.0)
            meas_xp = measured.get(a_low)
            eff_xp = meas_xp if meas_xp is not None else est_xp
            gear_bonus = min(300.0, float(gear_opp_by_area.get(a_low, 0)) * 50.0)

            is_hub_only = (a_low == "knat" and meas_xp is None and est_xp <= 0.0)
            entry = {
                **row,
                "effective_max_level": max_l,
                "measured_xp_per_hour": meas_xp,
                "effective_xp_per_hour": eff_xp,
                "gear_opportunity_count": int(gear_opp_by_area.get(a_low, 0)),
                "gear_opportunity_bonus": gear_bonus,
                "is_hub_only": is_hub_only,
            }
            if a_low == cur_low:
                current_entry = entry

            if is_hub_only:
                continue
            if self._area_is_all_dangerous(a_name):
                continue
            if self.gate is not None and self.gate.is_on_cooldown(f"planner:unreachable_zone:{a_low}"):
                continue
            if area_readiness is not None:
                try:
                    if not area_readiness.evaluate_area_for_mapping(a_name).safe:
                        continue
                except Exception:
                    pass
            if level > max_l:
                continue
            if min_l > level + 2:
                continue
            candidates.append(entry)

        candidates.sort(
            key=lambda c: (
                1 if c["min_level"] <= level <= c["effective_max_level"] else 0,
                1 if c["effective_max_level"] - c["min_level"] <= 60 else 0,
                c["effective_xp_per_hour"] + c.get("gear_opportunity_bonus", 0.0),
                -abs(((c["min_level"] + c["effective_max_level"]) / 2.0) - level),
                c["min_level"],
            ),
            reverse=True,
        )

        best = candidates[0] if candidates else None
        if not best:
            return {
                "should_switch": False,
                "recommended_area": cur_area or None,
                "reason": "no_better_area_in_ladder",
                "current_area": cur_area,
                "leave_keep_level": leave_keep,
                "candidates": candidates,
            }

        best_low = best["area"].lower()
        if not cur_area:
            return {
                "should_switch": True,
                "recommended_area": best["area"],
                "reason": f"area_ladder_select:{best['area']} (Lv{level}, est_xp_hr={best['effective_xp_per_hour']})",
                "current_area": cur_area,
                "leave_keep_level": leave_keep,
                "candidates": candidates,
            }

        if cur_low == "hobgoblin keep" and level > leave_keep:
            next_non_keep = next((c for c in candidates if c["area"].lower() != "hobgoblin keep"), best)
            return {
                "should_switch": next_non_keep["area"].lower() != cur_low,
                "recommended_area": next_non_keep["area"],
                "reason": (
                    f"Graduated Hobgoblin Keep (Lv{level} > leave_keep_level={leave_keep}); "
                    f"advancing to {next_non_keep['area']}"
                ),
                "current_area": cur_area,
                "leave_keep_level": leave_keep,
                "candidates": candidates,
            }

        if current_entry is not None and level > current_entry["effective_max_level"]:
            return {
                "should_switch": best_low != cur_low,
                "recommended_area": best["area"],
                "reason": (
                    f"Level {level} exceeded '{cur_area}' max_level {current_entry['effective_max_level']}; "
                    f"switching to {best['area']}"
                ),
                "current_area": cur_area,
                "leave_keep_level": leave_keep,
                "candidates": candidates,
            }

        cur_measured = measured.get(cur_low)
        if cur_measured is not None and best_low != cur_low:
            if cur_measured < best["effective_xp_per_hour"]:
                return {
                    "should_switch": True,
                    "recommended_area": best["area"],
                    "reason": (
                        f"'{cur_area}' XP/hr ({cur_measured:.0f}) fell below '{best['area']}' "
                        f"estimate ({best['effective_xp_per_hour']:.0f}); advancing"
                    ),
                    "current_area": cur_area,
                    "leave_keep_level": leave_keep,
                    "candidates": candidates,
                }

        return {
            "should_switch": False,
            "recommended_area": cur_area,
            "reason": f"Staying in '{cur_area}' (Lv{level})",
            "current_area": cur_area,
            "leave_keep_level": leave_keep,
            "candidates": candidates,
        }

    async def follow_route_hint(
        self,
        area_name: str,
        *,
        mapper: Any,
        route_hint: Optional[str] = None,
        confirm_markers: tuple[str, ...] = (),
    ) -> dict[str, Any]:
        """Follow a seeded route hint step-by-step ONLY over valid exits, confirming by room text."""
        rows = self.db.get_area_ladder(area_name)
        hint = route_hint or (rows[0].get("route_hint") if rows else None)
        if not hint:
            return {"arrived": False, "verified": False, "reason": "no_route_hint"}

        tokens = [t.strip().lower() for t in re.split(r"[\s,]+", hint) if t.strip()]
        steps_taken = 0
        for tok in tokens:
            canon = STANDARD_DIRS.get(tok)
            if not canon:
                return {"arrived": False, "verified": False, "reason": f"invalid_direction:{tok}", "steps": steps_taken}
            cur_key = mapper.current_room_key or self.db.get_character_state().get("room_key")
            if cur_key:
                exits = {e["direction"].lower(): e for e in self.db.get_room_exits(cur_key)}
                if exits and canon not in exits:
                    return {
                        "arrived": False,
                        "verified": False,
                        "reason": f"unverified_exit:{canon}_not_in_{cur_key}",
                        "steps": steps_taken,
                    }
                if canon in exits and exits[canon].get("blocked_reason"):
                    return {
                        "arrived": False,
                        "verified": False,
                        "reason": f"blocked_exit:{canon}",
                        "steps": steps_taken,
                    }
            ok_m, _ = await mapper.step_move(canon)
            if not ok_m:
                return {"arrived": False, "verified": False, "reason": f"move_failed:{canon}", "steps": steps_taken}
            steps_taken += 1

        st = self.db.get_character_state()
        rm = self.db.get_room(st.get("room_key")) if st.get("room_key") else None
        room_blob = " ".join(
            str(x or "")
            for x in (
                st.get("room_area"),
                st.get("room_title"),
                rm.get("description") if rm else "",
            )
        ).lower()
        markers = [m.lower() for m in confirm_markers if m] or [area_name.lower()]
        confirmed = any(m in room_blob for m in markers)
        if confirmed:
            existing = rows[0] if rows else {}
            self.db.upsert_area_ladder(
                area=area_name,
                min_level=int(existing.get("min_level") or 1),
                max_level=int(existing.get("max_level") or 100),
                hub=existing.get("hub"),
                source=str(existing.get("source") or "user_seed"),
                verified=True,
                route_hint=hint,
                notes=existing.get("notes"),
                est_xp_per_hour=float(existing.get("est_xp_per_hour") or 0.0),
            )
        return {
            "arrived": True,
            "verified": confirmed,
            "steps": steps_taken,
            "room_key": st.get("room_key"),
            "room_area": st.get("room_area"),
        }

    # ------------------------------------------------------------------
    # Roaming Aggressive Mobs
    # ------------------------------------------------------------------
    def is_roaming_aggro_mob(self, mob_name: str) -> bool:
        return self.db.match_roaming_aggro(mob_name) is not None

    def register_mob_appearance(self, mob_name: str, room_key: Optional[str] = None) -> None:
        clean = strip_ansi(mob_name).strip()
        if not clean:
            return
        self._recent_appearances[clean.lower()] = {
            "mob_name": clean,
            "room_key": room_key or self.db.get_character_state().get("room_key"),
            "ts": self._clock(),
        }
        if self.is_roaming_aggro_mob(clean):
            st = self.db.get_character_state()
            pat = _normalize_roaming_pattern(clean)
            self.db.upsert_roaming_aggro(
                pat,
                clean,
                room_key=room_key or st.get("room_key"),
                area=st.get("room_area"),
                increment_incidents=True,
            )

    def record_mob_attack(
        self,
        attacker: str,
        *,
        bot_initiated: bool = False,
        room_key: Optional[str] = None,
        area: Optional[str] = None,
        entry_round_open: bool = False,
    ) -> bool:
        """Learn any mob that attacks within 1 round of appearing into `roaming_aggro`."""
        clean = strip_ansi(attacker).strip()
        if not clean or bot_initiated:
            return False

        now = self._clock()
        low = clean.lower()
        app = self._recent_appearances.get(low)
        if app is None:
            # Partial token match (e.g., "shadow hound" vs "a shadow hound")
            for k, v in self._recent_appearances.items():
                if k in low or low in k:
                    app = v
                    break

        recent_appearance = app is not None and (now - float(app.get("ts") or 0.0)) <= 12.0
        if not (entry_round_open or recent_appearance or self.is_roaming_aggro_mob(clean)):
            return False

        st = self.db.get_character_state()
        r_key = room_key or st.get("room_key")
        a_name = area or st.get("room_area")
        pat = _normalize_roaming_pattern(clean)
        self.db.upsert_roaming_aggro(
            pat,
            clean,
            source="observed_fast_aggro",
            room_key=r_key,
            area=a_name,
            notes="Attacked within 1 round of appearing",
            increment_incidents=True,
        )
        self.flag_roaming_threat(clean, room_key=r_key)
        return True

    def flag_roaming_threat(
        self,
        mob_name: str,
        *,
        direction_from: str = "",
        room_key: Optional[str] = None,
    ) -> dict[str, Any]:
        st = self.db.get_character_state()
        r_key = room_key or st.get("room_key")
        payload = {
            "mob_name": mob_name.strip(),
            "direction_from": direction_from.strip().lower(),
            "room_key": r_key,
            "ts": self._clock(),
            "detected_at": utc_now_iso(),
        }
        self.db.set_kv("roaming_aggro_alert", payload)
        active_t = str(self.db.get_kv("active_hunt_target") or "").strip().lower()
        if active_t and (active_t in mob_name.lower() or mob_name.lower() in active_t):
            self.db.set_kv("active_hunt_target", None)
        return payload

    def has_active_roaming_threat(
        self, player_state: Optional[dict[str, Any]] = None
    ) -> Optional[dict[str, Any]]:
        alert = self.db.get_kv("roaming_aggro_alert")
        if not isinstance(alert, dict) or not alert.get("mob_name"):
            return None
        st = player_state or self.db.get_character_state()
        cur_room = st.get("room_key")
        alert_room = alert.get("room_key")
        if alert_room and cur_room and cur_room != alert_room and not st.get("in_combat"):
            # Already moved away from that room
            self.db.set_kv("roaming_aggro_alert", None)
            return None
        return alert

    async def retreat_from_roaming_aggro(
        self,
        *,
        mapper: Optional[Any] = None,
        combat: Optional[Any] = None,
    ) -> dict[str, Any]:
        """Leave away from a roaming aggro mob or recall; NEVER use random `flee`."""
        alert = self.db.get_kv("roaming_aggro_alert") or {}
        st = self.db.get_character_state()
        cur_room = st.get("room_key")
        dir_from = str(alert.get("direction_from") or "").strip().lower()
        in_combat = bool(st.get("in_combat")) or (combat is not None and combat.active_fight is not None)

        flee_is_random = False
        if combat is not None and hasattr(combat, "is_flee_direction_random"):
            flee_is_random = bool(combat.is_flee_direction_random())
        else:
            fbody = self.db.get_help_topic_body("flee") or ""
            flee_is_random = "random" in fbody.lower()

        # 1. Try walking out via a safe exit away from `direction_from` when not blocked by combat
        if not in_combat and mapper is not None and cur_room:
            exits = self.db.get_room_exits(cur_room)
            safe_exits: list[dict[str, Any]] = []
            for ex in exits:
                if ex.get("blocked_reason") or ex.get("is_locked"):
                    continue
                dest_key = ex.get("to_room_key")
                if dest_key:
                    dest_rm = self.db.get_room(dest_key)
                    if dest_rm and (dest_rm.get("dangerous") or dest_rm.get("aggro_on_entry")):
                        continue
                safe_exits.append(ex)
            # Prefer direction different from where mob arrived
            safe_exits.sort(key=lambda e: 1 if e["direction"].lower() == dir_from else 0)
            for ex in safe_exits:
                ok_m, new_key = await mapper.step_move(ex["direction"], expected_to_key=ex.get("to_room_key"))
                if ok_m:
                    self.db.set_kv("roaming_aggro_alert", None)
                    return {
                        "retreated": True,
                        "method": "move_away",
                        "direction": ex["direction"],
                        "to_room_key": new_key,
                        "used_flee": False,
                    }

        # 2. If flee is random (or walking wasn't possible), use `recall` / `word of recall` — NEVER random `flee`
        if not flee_is_random and in_combat:
            # Still prefer recall over random flee; only consider safe directed escape if non-random
            pass

        recall_menu_phrases = (
            "possible recall locations",
            "recall point set to:",
            "does not actually recall",
            "sets your recall point",
            "choose recall:",
        )
        plain_sets_only = bool(self.db.get_kv("plain_recall_sets_point_only"))
        if not plain_sets_only:
            try:
                res = await self.gate.send("recall", cooldown_key="ladder:roaming_recall")
                r_low = "\n".join(str(l) for l in (res.lines or [])).lower()
                if any(p in r_low for p in recall_menu_phrases):
                    self.db.set_kv("plain_recall_sets_point_only", True)
                    plain_sets_only = True
                elif res.outcome == "ok":
                    self.db.update_character_vitals(in_combat=0)
                    if combat is not None and getattr(combat, "active_fight", None) is not None:
                        combat.active_fight = None
                    self.db.set_kv("roaming_aggro_alert", None)
                    return {
                        "retreated": True,
                        "method": "recall",
                        "used_flee": False,
                        "random_flee_blocked": flee_is_random,
                    }
            except FailedActionError as exc:
                if not plain_sets_only:
                    return {"retreated": False, "method": "recall", "reason": str(exc), "used_flee": False}

        st_now = self.db.get_character_state()
        if self.db.character_has_usable_skill(
            st_now.get("class_name"),
            "word of recall",
            int(st_now.get("level") or 1),
            char_name=st_now.get("char_name"),
        ):
            try:
                wres = await self.gate.send("cast 'word of recall'", cooldown_key="ladder:roaming_wor")
                if wres.outcome == "ok":
                    self.db.update_character_vitals(in_combat=0)
                    if combat is not None and getattr(combat, "active_fight", None) is not None:
                        combat.active_fight = None
                    self.db.set_kv("roaming_aggro_alert", None)
                    return {
                        "retreated": True,
                        "method": "word_of_recall",
                        "used_flee": False,
                        "random_flee_blocked": flee_is_random,
                    }
            except FailedActionError as exc:
                return {"retreated": False, "method": "word_of_recall", "reason": str(exc), "used_flee": False}

        return {"retreated": False, "method": "none", "used_flee": False}


class KnatSurveyManager:
    """First-arrival street survey, guard safety & laws, gold-floored shopping, and hub services for Knat."""

    def __init__(
        self,
        db: BotDatabase,
        gate: CommandGate,
        *,
        catalogue: Optional[Any] = None,
        equipment: Optional[Any] = None,
        supplies: Optional[Any] = None,
        survival: Optional[Any] = None,
        ladder: Optional[AreaLadderManager] = None,
        config: Optional[BotConfig] = None,
        is_stopped: Optional[Callable[[], bool]] = None,
        clock: Optional[Callable[[], float]] = None,
        knowledge: Optional[Any] = None,
        world_intel: Optional[Any] = None,
        wall_clock: Optional[Callable[[], float]] = None,
    ) -> None:
        self.db = db
        self.gate = gate
        self.catalogue = catalogue
        self.equipment = equipment
        self.supplies = supplies
        self.survival = survival
        self.ladder = ladder
        self.config = config or BotConfig()
        self.is_stopped = is_stopped or (lambda: False)
        self._monotonic_clock = clock
        self._clock = clock or time.monotonic
        self.knowledge = knowledge
        self.world_intel = world_intel
        self._wall_clock = wall_clock
        self._service_backoff_until: dict[str, float] = {}

    def _now_utc(self) -> float:
        if self._wall_clock is not None:
            return float(self._wall_clock())
        surv_utc = getattr(self.survival, "_now_utc", None)
        if callable(surv_utc):
            return float(surv_utc())
        if self._monotonic_clock is not None and self._monotonic_clock is not time.monotonic:
            val = float(self._clock())
            return val if val >= 1_000_000_000.0 else (1_700_000_000.0 + val)
        return float(time.time())

    def _char_level_for_path(self, player_state: Optional[dict[str, Any]] = None) -> Optional[int]:
        st = player_state or self.db.get_character_state()
        raw_lvl = st.get("level")
        return int(raw_lvl) if raw_lvl is not None else None

    def is_service_backed_off(self, role: str) -> bool:
        return self._clock() < self._service_backoff_until.get(role, 0.0)

    # ------------------------------------------------------------------
    # Guard Hunting Safety (`allow_guard_hunting` + `help laws` / guard help)
    # ------------------------------------------------------------------
    @staticmethod
    def is_guard_mob(mob_name: str) -> bool:
        return bool(GUARD_MOB_RE.search(mob_name or ""))

    def can_attack_guard(self) -> tuple[bool, str]:
        if not bool(getattr(self.config, "allow_guard_hunting", False)):
            return False, "allow_guard_hunting_is_false"
        laws_rep = self.db.get_kv("guard_laws_report")
        if not isinstance(laws_rep, dict) or not laws_rep.get("reported_to_user"):
            return False, "help_laws_and_guard_help_not_read_and_reported"
        return True, "ok"

    async def inspect_guard_laws_and_help(self) -> dict[str, Any]:
        """Read `help laws` and guard help before ever considering guard hunting; report consequences."""
        captured: dict[str, str] = {}
        for topic in ("laws", "guard", "guards"):
            body = self.db.get_help_topic_body(topic)
            if body is None and not self.gate.is_on_cooldown(f"knat:help:{topic}"):
                try:
                    res = await self.gate.send(f"help {topic}", cooldown_key=f"knat:help:{topic}")
                    if res.outcome == "ok" and res.lines:
                        raw = "\n".join(res.lines)
                        body = "\n".join(strip_ansi(l) for l in res.lines).strip()
                        if body and "no help on" not in body.lower():
                            self.db.save_command_capture(f"help {topic}", raw, body)
                            self.db.upsert_help_topic(
                                primary_keyword=topic.upper(),
                                min_level=0,
                                aliases=[topic.upper()],
                                keywords_raw=topic.upper(),
                                body_raw_ansi=raw,
                                body_plain=body,
                            )
                except FailedActionError:
                    pass
            if body and "no help on" not in body.lower():
                captured[topic] = body

        combined = "\n".join(captured.values())
        consequences: list[str] = []
        low = combined.lower()
        for kw, desc in (
            ("killer", "ATTACKING_CITIZENS_OR_GUARDS_FLAGS_KILLER"),
            ("wanted", "WANTED_FLAG_TRIGGERED"),
            ("jail", "ARREST_OR_JAIL_PENALTY"),
            ("fine", "GOLD_FINE_PENALTY"),
            ("attack", "GUARDS_ATTACK_CRIMINALS_ON_SIGHT"),
            ("death", "EXECUTION_OR_DEATH_RISK"),
            ("alignment", "ALIGNMENT_LOSS_PENALTY"),
        ):
            if kw in low:
                consequences.append(desc)

        report = {
            "topics_read": sorted(captured.keys()),
            "consequences": consequences,
            "summary": (
                f"Guard laws read ({', '.join(sorted(captured.keys())) or 'none'}); "
                f"consequences: {', '.join(consequences) or 'unknown — keep allow_guard_hunting=False'}"
            ),
            "raw_excerpt": combined[:800],
            "reported_to_user": True,
            "updated_at": utc_now_iso(),
        }
        self.db.set_kv("guard_laws_report", report)
        return report

    # ------------------------------------------------------------------
    # Survey Stop Checks & Room Entity Recording
    # ------------------------------------------------------------------
    def needs_survey(self, player_state: Optional[dict[str, Any]] = None) -> bool:
        st = player_state or self.db.get_character_state()
        area = str(st.get("room_area") or "").strip().lower()
        if area != "knat":
            return False
        if bool(self.db.get_kv("knat_survey_done")):
            return False
        if self.survival is not None and self.survival.corpse_time_remaining() is not None:
            return False
        return True

    def _check_survey_stop(self, start_hp: int, lines: Optional[list[str]] = None) -> Optional[str]:
        if self.is_stopped():
            return "stopped"
        if self.survival is not None and self.survival.corpse_time_remaining() is not None:
            return "corpse_timer_active"
        st = self.db.get_character_state()
        if bool(st.get("in_combat")):
            return "hostile_appeared"
        hp_cur = int(st.get("hp_cur") or 0)
        if start_hp > 0 and hp_cur < start_hp:
            return "hp_dropped"
        if self.ladder is not None and self.ladder.has_active_roaming_threat(st) is not None:
            return "hostile_appeared"
        if lines:
            for raw in lines:
                clean = strip_ansi(raw).strip()
                if not clean:
                    continue
                low = clean.lower()
                if self.ladder is not None and self.ladder.is_roaming_aggro_mob(clean):
                    return "hostile_appeared"
                if re.search(r"\b(?:hits|slashes|bites|strikes|mauls|claws|attacks)\s+you\b", low):
                    return "hostile_appeared"
                if "aggro" in low and not self.is_guard_mob(clean):
                    return "hostile_appeared"
        return None

    def _mob_keyword(self, mob_line: str) -> str:
        name = re.sub(
            r"\s+(?:is standing here|stands here|is here|is sneaking around here|floats here).*$",
            "",
            strip_ansi(mob_line).strip(),
            flags=re.IGNORECASE,
        ).strip(" .")
        tokens = [
            t.strip(".,!?:;'\"")
            for t in name.split()
            if t.strip(".,!?:;'\"") and t.lower() not in {"a", "an", "the", "knat"}
        ]
        if any("guard" == t.lower() for t in name.split()):
            return "guard"
        return tokens[-1] if tokens else "mob"

    async def _inspect_knat_room(
        self,
        room_key: str,
        *,
        lines: Optional[list[str]] = None,
        start_hp: int = 1,
    ) -> dict[str, Any]:
        rm = self.db.get_room(room_key) or {}
        r_vnum = rm.get("vnum")
        title = str(rm.get("title") or "")
        desc = str(rm.get("description") or "")

        room_lines: list[str] = list(lines or [])
        if not room_lines:
            try:
                lres = await self.gate.send("look", cooldown_key=f"knat:look:{room_key}")
                if lres.outcome == "ok" and lres.lines:
                    room_lines = [strip_ansi(l).strip() for l in lres.lines if strip_ansi(l).strip()]
            except FailedActionError:
                pass

        stop_why = self._check_survey_stop(start_hp, room_lines)
        if stop_why:
            return {"stopped": True, "reason": stop_why}

        mobs_seen: list[str] = []
        if rm.get("mobs_seen_json"):
            try:
                mobs_seen = [str(m) for m in json.loads(rm["mobs_seen_json"]) if str(m).strip()]
            except json.JSONDecodeError:
                mobs_seen = []

        # Also pull mob lines directly from room_lines if mobs_seen wasn't populated
        for rl in room_lines:
            if rl.startswith("[") or rl.lower().startswith("exits:"):
                continue
            if (
                re.search(r"\b(?:stands here|is here|is standing here|patrols here|walks by|is resting here)\b", rl, re.IGNORECASE)
                or GUARD_MOB_RE.search(rl)
                or THEODORE_RE.search(rl)
                or NESTOR_RE.search(rl)
            ) and rl not in mobs_seen:
                mobs_seen.append(rl)

        # Hostile check against known aggro mobs in room
        for m in mobs_seen:
            clean_m = re.sub(
                r"\s+(?:is standing here|stands here|is here|patrols here|is resting here).*$",
                "",
                m,
                flags=re.IGNORECASE,
            ).strip(" .")
            if self.ladder is not None and self.ladder.is_roaming_aggro_mob(clean_m):
                return {"stopped": True, "reason": "hostile_appeared", "hostile_mob": clean_m}
            m_row = self.db.get_mob(clean_m)
            if m_row and int(m_row.get("aggro") or 0) == 1 and not self.is_guard_mob(clean_m):
                return {"stopped": True, "reason": "hostile_appeared", "hostile_mob": clean_m}

        recorded_entities: list[str] = []
        joined_blob = "\n".join([title, desc] + room_lines + mobs_seen)
        # The starter chest room is literally described as being "before the Smithy".
        # Do not turn that directional reference into a false blacksmith/shop location.
        pre_smithy_reference = bool(
            re.search(r"\bbefore\s+the\s+smithy\b", f"{title}\n{desc}", re.IGNORECASE)
            or (
                re.search(r"\bplain\s+underground\s+room\b", title, re.IGNORECASE)
                and re.search(r"\bsmithy\b", joined_blob, re.IGNORECASE)
            )
        )
        explicit_smithy_presence = bool(
            re.search(
                r"\b(?:gurg|cyclopean\s+blacksmith|blacksmith|weaponsmith|weapon\s+smith|armourer|armorer)\b",
                joined_blob,
                re.IGNORECASE,
            )
        )
        context_only_smithy_reference = pre_smithy_reference and not explicit_smithy_presence

        # 1. Quest clerk
        clerk = detect_quest_clerk_info(room_lines or [joined_blob])
        if clerk:
            self.db.upsert_quest_giver(
                mob_name=clerk["mob_name"],
                room_key=room_key,
                area="Knat",
                trigger_text=clerk["trigger_text"],
                requested_phrase=clerk["requested_phrase"],
            )
            self.db.mark_room_quest_hub(room_key, True)
            self.db.upsert_knat_entity(
                entity_key=f"quest_clerk::{room_key}",
                name=clerk["mob_name"],
                role="quest_clerk",
                room_key=room_key,
                room_vnum=r_vnum,
                details={"requested_phrase": clerk.get("requested_phrase")},
            )
            recorded_entities.append(f"quest_clerk:{clerk['mob_name']}")

        # 2. Blacksmith / Bank / Trainer / Theodore Dobbins / Nestor
        if BLACKSMITH_RE.search(joined_blob) and not context_only_smithy_reference:
            self.db.upsert_knat_entity(
                entity_key=f"blacksmith::{room_key}",
                name=title or "Knat Blacksmith",
                role="blacksmith",
                room_key=room_key,
                room_vnum=r_vnum,
            )
            recorded_entities.append("blacksmith")

        if BANK_RE.search(joined_blob):
            self.db.upsert_knat_entity(
                entity_key=f"bank::{room_key}",
                name=title or "Knat Bank",
                role="bank",
                room_key=room_key,
                room_vnum=r_vnum,
            )
            recorded_entities.append("bank")

        if TRAINER_RE.search(joined_blob):
            self.db.upsert_knat_entity(
                entity_key=f"trainer::{room_key}",
                name=title or "Knat Trainer",
                role="trainer",
                room_key=room_key,
                room_vnum=r_vnum,
            )
            recorded_entities.append("trainer")

        if THEODORE_RE.search(joined_blob):
            self.db.upsert_knat_entity(
                entity_key="theodore_dobbins",
                name="Theodore Dobbins",
                role="theodore_dobbins",
                room_key=room_key,
                room_vnum=r_vnum,
                is_mobile=True,
                details={"last_room_title": title},
            )
            recorded_entities.append("theodore_dobbins")

        # 3. Guards (`look <guard>` -> items seen with source="Knat guard", NEVER attack)
        for m_line in mobs_seen:
            if self.is_guard_mob(m_line):
                g_name = re.sub(
                    r"\s+(?:is standing here|stands here|is here|patrols here).*$",
                    "",
                    m_line,
                    flags=re.IGNORECASE,
                ).strip(" .") or "Knat guard"
                kw = self._mob_keyword(m_line)
                eq_items: list[dict[str, Any]] = []
                if self.catalogue is not None:
                    eq_items = await self.catalogue.inspect_mob_equipment(
                        kw, g_name, room_key=room_key, source="Knat guard"
                    )
                self.db.upsert_knat_entity(
                    entity_key=f"guard::{room_key}::{g_name.lower()}",
                    name=g_name,
                    role="guard",
                    room_key=room_key,
                    room_vnum=r_vnum,
                    details={"equipment": [it["raw_item"] for it in eq_items]},
                )
                recorded_entities.append(f"guard:{g_name}")

        # 4. Shop, Nestor, and Theodore Dobbins (`list` via catalogue with Charisma).
        # Theodore is a known wandering Knat shopkeeper; his presence is itself
        # sufficient evidence to query the current room's stock.
        is_nestor_here = bool(NESTOR_RE.search(joined_blob))
        is_theodore_here = any(THEODORE_RE.search(m) for m in mobs_seen)
        shop_hint = (
            bool(SHOP_HINT_RE.search(joined_blob)) or is_theodore_here
        ) and not context_only_smithy_reference
        if is_nestor_here or shop_hint:
            keeper = (
                "Nestor" if is_nestor_here
                else "Theodore Dobbins" if is_theodore_here
                else (title or f"Shopkeeper_{r_vnum or room_key}")
            )
            if not is_nestor_here:
                for m_line in mobs_seen:
                    if not self.is_guard_mob(m_line) and not THEODORE_RE.search(m_line):
                        cand = re.sub(
                            r"\s+(?:is standing here|stands here|is here|smiles warmly).*$",
                            "",
                            m_line,
                            flags=re.IGNORECASE,
                        ).strip(" .")
                        if cand:
                            keeper = cand
                            break
            if self.catalogue is not None:
                if self.supplies is not None and self.db.get_character_state().get("charisma") is None:
                    await self.supplies.ensure_score_stats()
                shop_res = await self.catalogue.catalogue_shop(keeper, room_key=room_key)
                if int(shop_res.get("count") or 0) > 0:
                    role_name = "nestor" if is_nestor_here else "shop"
                    self.db.upsert_knat_entity(
                        entity_key=f"{role_name}::{room_key}::{keeper.lower()}",
                        name=keeper,
                        role=role_name,
                        room_key=room_key,
                        room_vnum=r_vnum,
                        details={
                            "shop_key": shop_res.get("shop_key"),
                            "item_count": shop_res.get("count"),
                            "charisma_seen": shop_res.get("charisma_seen"),
                        },
                    )
                    if is_nestor_here:
                        self.db.upsert_knat_entity(
                            entity_key=f"shop::{room_key}::nestor",
                            name="Nestor",
                            role="shop",
                            room_key=room_key,
                            room_vnum=r_vnum,
                            details={
                                "shop_key": shop_res.get("shop_key"),
                                "item_count": shop_res.get("count"),
                                "charisma_seen": shop_res.get("charisma_seen"),
                            },
                        )
                        # Link Nestor room to seeded scroll_wehesl so restock planner knows where to go
                        for it in shop_res.get("items", []):
                            if HEAL_ITEM_RE.search(it.get("item_name", "")):
                                self.db.upsert_consumable(
                                    item_key="scroll_wehesl",
                                    item_name=it["item_name"],
                                    keyword="wehesl",
                                    item_type="scroll",
                                    role="healing",
                                    effects=["heal"],
                                    source_type="shop",
                                    source_name="Nestor",
                                    source_room_key=room_key,
                                    price=int(it.get("price") or 15),
                                )
                    # A newly observed shop invalidates a prior one-time shopping completion.
                    self.db.set_kv("knat_shopping_done", False)
                    recorded_entities.append(f"{role_name}:{keeper}")

        return {"stopped": False, "entities": recorded_entities}

    async def run_street_survey(
        self,
        *,
        mapper: Optional[Any] = None,
        max_rooms: int = 40,
    ) -> dict[str, Any]:
        """Walk every Knat street room over verified paths recording shops, guards, and hub NPCs."""
        st = self.db.get_character_state()
        start_hp = int(st.get("hp_cur") or 0)
        stop_why = self._check_survey_stop(start_hp)
        if stop_why:
            return {"completed": False, "stopped_reason": stop_why, "rooms_surveyed": 0}

        if self.supplies is not None and (st.get("charisma") is None or st.get("gold") is None):
            await self.supplies.ensure_score_stats()

        surveyed_list = list(self.db.get_kv("knat_surveyed_rooms", []) or [])
        surveyed_set = set(surveyed_list)
        cur_room = self.db.get_character_state().get("room_key")
        if mapper is not None and getattr(mapper, "current_room_key", None):
            cur_room = mapper.current_room_key

        rooms_visited_now = 0
        entities_found: list[str] = []

        while rooms_visited_now < max_rooms:
            stop_why = self._check_survey_stop(start_hp)
            if stop_why:
                return {
                    "completed": False,
                    "stopped_reason": stop_why,
                    "rooms_surveyed": len(surveyed_set),
                    "entities": entities_found,
                }

            cur_room = self.db.get_character_state().get("room_key") or (
                mapper.current_room_key if mapper is not None else None
            )
            if not cur_room:
                break

            if cur_room not in surveyed_set:
                insp = await self._inspect_knat_room(cur_room, start_hp=start_hp)
                if insp.get("stopped"):
                    return {
                        "completed": False,
                        "stopped_reason": insp.get("reason"),
                        "hostile_mob": insp.get("hostile_mob"),
                        "rooms_surveyed": len(surveyed_set),
                        "entities": entities_found,
                    }
                surveyed_set.add(cur_room)
                self.db.set_kv("knat_surveyed_rooms", sorted(surveyed_set))
                entities_found.extend(insp.get("entities") or [])
                rooms_visited_now += 1

            # Find next unsurveyed Knat room reachable via verified exits
            knat_rooms = self.db.conn.execute(
                "SELECT room_key FROM rooms WHERE LOWER(area) = 'knat' AND dangerous = 0 AND aggro_on_entry = 0 ORDER BY vnum ASC"
            ).fetchall()
            pending_targets = [r["room_key"] for r in knat_rooms if r["room_key"] not in surveyed_set]

            moved = False
            if mapper is not None and pending_targets:
                char_lvl = self._char_level_for_path()
                now_utc = self._now_utc()
                for tgt in pending_targets:
                    path = find_shortest_path(
                        self.db,
                        cur_room,
                        tgt,
                        avoid_dangerous=True,
                        char_level=char_lvl,
                        now_utc=now_utc,
                    )
                    if path:
                        for d, nxt in path:
                            stop_why = self._check_survey_stop(start_hp)
                            if stop_why:
                                return {
                                    "completed": False,
                                    "stopped_reason": stop_why,
                                    "rooms_surveyed": len(surveyed_set),
                                    "entities": entities_found,
                                }
                            ok_m, moved_key = await mapper.step_move(d, expected_to_key=nxt)
                            if not ok_m:
                                break
                            moved = True
                        if moved:
                            break

            # Also explore verified unvisited exits from current Knat room that stay inside Knat / streets
            if not moved and mapper is not None:
                exits = self.db.get_room_exits(cur_room)
                for ex in exits:
                    if ex.get("blocked_reason") or ex.get("is_locked"):
                        continue
                    dest_key = ex.get("to_room_key")
                    if dest_key:
                        dest_rm = self.db.get_room(dest_key)
                        if dest_rm and str(dest_rm.get("area") or "").lower() != "knat":
                            continue
                        if dest_key in surveyed_set:
                            continue
                    ok_m, new_key = await mapper.step_move(ex["direction"], expected_to_key=dest_key)
                    if ok_m and new_key:
                        new_rm = self.db.get_room(new_key)
                        if new_rm and str(new_rm.get("area") or "").lower() != "knat":
                            # Stepped outside Knat boundary — step back immediately via reverse/recall
                            opp = {"north": "south", "south": "north", "east": "west", "west": "east", "up": "down", "down": "up", "northeast": "southwest", "southwest": "northeast", "northwest": "southeast", "southeast": "northwest"}.get(ex["direction"])
                            if opp:
                                await mapper.step_move(opp)
                            continue
                        moved = True
                        break

            if not moved:
                break

        # Completed if no known unsurveyed Knat street rooms remain
        knat_remaining = [
            r["room_key"]
            for r in self.db.conn.execute(
                "SELECT room_key FROM rooms WHERE LOWER(area) = 'knat' AND dangerous = 0 AND aggro_on_entry = 0"
            ).fetchall()
            if r["room_key"] not in surveyed_set
        ]
        done = len(knat_remaining) == 0
        if done:
            self.db.set_kv("knat_survey_done", True)
        self.write_knat_report()
        return {
            "completed": done,
            "stopped_reason": None if done else "partial_reachability",
            "rooms_surveyed": len(surveyed_set),
            "entities": entities_found,
        }

    # ------------------------------------------------------------------
    # Multi-Currency Helpers & Verified Bank Support
    # ------------------------------------------------------------------
    def _effective_copper_and_gold(
        self, player_state: Optional[dict[str, Any]] = None
    ) -> tuple[int, int]:
        if self.supplies is not None and hasattr(self.supplies, "effective_funds") and player_state is None:
            eff_gold, eff_copper = self.supplies.effective_funds()
            return int(eff_copper), int(eff_gold)
        st = player_state or self.db.get_character_state()
        gold = int(st.get("gold") or 0)
        copper = int(st.get("total_copper") or 0)
        if copper > 0:
            eff_gold = max(gold, copper // 100)
            eff_copper = max(copper, gold * 100)
        else:
            eff_gold = gold
            eff_copper = gold * 100
        return eff_copper, eff_gold

    def _debit_funds(self, price: int, currency: str, *, inv_delta: int = 0) -> tuple[int, int]:
        st = self.db.get_character_state()
        prev_copper = int(st.get("total_copper") or 0)
        eff_copper, _ = self._effective_copper_and_gold(st)
        cost_copper = normalize_currency_to_copper(price, currency)
        new_copper = max(0, eff_copper - cost_copper)
        new_gold = new_copper // 100
        updates: dict[str, Any] = {"gold": new_gold}
        if prev_copper > 0 or (new_copper % 100) != 0:
            updates["total_copper"] = new_copper
        if inv_delta:
            updates["inventory_count"] = max(0, int(st.get("inventory_count") or 0) + inv_delta)
        self.db.update_character_vitals(**updates)
        return new_copper, new_gold

    def _credit_funds(self, amount: int, currency: str = "gold") -> tuple[int, int]:
        st = self.db.get_character_state()
        prev_copper = int(st.get("total_copper") or 0)
        eff_copper, _ = self._effective_copper_and_gold(st)
        add_copper = normalize_currency_to_copper(amount, currency)
        new_copper = eff_copper + add_copper
        new_gold = new_copper // 100
        if prev_copper > 0 or (new_copper % 100) != 0:
            self.db.update_character_vitals(gold=new_gold, total_copper=new_copper)
        else:
            self.db.update_character_vitals(gold=new_gold)
        return new_copper, new_gold

    async def _ensure_bank_helps_read(self) -> dict[str, Optional[str]]:
        helps: dict[str, Optional[str]] = {}
        for topic in ("bank", "withdraw", "deposit", "balance"):
            body = self.db.get_help_topic_body(topic)
            if not body:
                cap = self.db.get_command_capture(f"help {topic}")
                if cap:
                    body = cap.get("plain_text")
            if body is None and not self.gate.is_on_cooldown(f"knat:help:{topic}"):
                try:
                    res = await self.gate.send(f"help {topic}", cooldown_key=f"knat:help:{topic}")
                    if res.outcome == "ok" and res.lines:
                        raw = "\n".join(res.lines)
                        plain = "\n".join(strip_ansi(l) for l in res.lines)
                        if plain.strip() and "no help on that word" not in plain.lower():
                            self.db.save_command_capture(f"help {topic}", raw, plain)
                            self.db.upsert_help_topic(
                                primary_keyword=topic.upper(),
                                min_level=0,
                                aliases=[topic.upper()],
                                keywords_raw=topic.upper(),
                                body_raw_ansi=raw,
                                body_plain=plain,
                            )
                            body = plain
                except FailedActionError:
                    pass
            helps[topic] = body
        return helps

    def _is_bank_command_verified(self, cmd_name: str, helps: dict[str, Optional[str]]) -> bool:
        c_low = cmd_name.strip().lower()
        for body in (helps.get(c_low), helps.get("bank")):
            if body and "no help on that word" not in body.lower() and c_low in body.lower():
                return True
        if self.db.get_command_registry_entry(c_low) is not None:
            return True
        return False

    def parse_bank_balance_lines(self, lines: list[str]) -> Optional[int]:
        joined = "\n".join(strip_ansi(l) for l in lines if strip_ansi(l).strip())
        if not joined:
            return None
        m_bank = IN_BANK_RE.search(joined)
        target_text = m_bank.group(1) if m_bank else joined

        m_tot = re.search(r"([\d,]+)\s+total\s+copper", target_text, re.IGNORECASE)
        if m_tot:
            total_c = int(m_tot.group(1).replace(",", ""))
            self.db.set_kv("bank_balance", {"total_copper": total_c, "gold": total_c // 100, "updated_at": utc_now_iso()})
            return total_c

        total_c = 0
        matched_any = False
        for pat, unit in (
            (re.compile(r"([\d,]+)\s+platinum", re.IGNORECASE), "platinum"),
            (re.compile(r"([\d,]+)\s+electrum", re.IGNORECASE), "electrum"),
            (re.compile(r"([\d,]+)\s+gold", re.IGNORECASE), "gold"),
            (re.compile(r"([\d,]+)\s+silver", re.IGNORECASE), "silver"),
            (re.compile(r"([\d,]+)\s+copper", re.IGNORECASE), "copper"),
        ):
            m = pat.search(target_text)
            if m:
                matched_any = True
                amt = int(m.group(1).replace(",", ""))
                total_c += normalize_currency_to_copper(amt, unit)
        if matched_any:
            self.db.set_kv("bank_balance", {"total_copper": total_c, "gold": total_c // 100, "updated_at": utc_now_iso()})
            return total_c
        return None

    async def ensure_bank_funds(
        self,
        needed_copper: int,
        *,
        mapper: Optional[Any] = None,
        gold_floor: int = 50,
        check_balance_if_unknown: bool = False,
    ) -> dict[str, Any]:
        """Withdraw from a verified Knat bank room when carried funds are insufficient."""
        eff_copper, eff_gold = self._effective_copper_and_gold()
        floor_copper = max(0, int(gold_floor)) * 100
        shortfall_copper = (int(needed_copper) + floor_copper) - eff_copper
        if shortfall_copper <= 0:
            return {"ok": True, "withdrawn_copper": 0, "reason": "already_enough_carried"}

        bank_rm = self.get_knat_hub_room("bank")
        if not bank_rm:
            return {"ok": False, "reason": "no_verified_bank_room"}

        bank_info = self.db.get_kv("bank_balance")
        bank_copper = int(bank_info.get("total_copper") or 0) if isinstance(bank_info, dict) else 0
        if bank_copper <= 0:
            if not check_balance_if_unknown:
                return {"ok": False, "reason": "no_known_bank_balance"}
            bal_res = await self.visit_knat_service("bank", mapper=mapper, action="balance")
            bank_copper = int(bal_res.get("bank_copper") or 0)
            if bank_copper <= 0:
                return {"ok": False, "reason": "bank_balance_zero_or_unknown"}

        withdraw_copper = min(bank_copper, shortfall_copper)
        withdraw_gold = max(1, (withdraw_copper + 99) // 100)
        if withdraw_gold * 100 > bank_copper:
            withdraw_gold = bank_copper // 100
        if withdraw_gold <= 0:
            return {"ok": False, "reason": "bank_balance_below_1_gold"}

        wres = await self.visit_knat_service(
            "bank",
            mapper=mapper,
            gold_floor=gold_floor,
            action="withdraw",
            amount=withdraw_gold,
            currency="gold",
        )
        return wres

    # ------------------------------------------------------------------
    # Shopping Within Gold Floor & Priority Order
    # ------------------------------------------------------------------
    def _current_heal_stock(self) -> int:
        if self.supplies is not None:
            return int(self.supplies.current_stock_summary().get("healing") or 0)
        rows = self.db.get_all_consumables(include_empty=False)
        return sum(int(r.get("count") or 0) for r in rows if str(r.get("role") or "").lower() == "healing")

    async def _attempt_shop_purchase(
        self,
        *,
        item_name: str,
        keyword: str,
        price: int,
        currency: str,
        category: str,
        shop_room_key: Optional[str],
        gold_floor: int,
        max_refused: int,
        mapper: Optional[Any] = None,
    ) -> dict[str, Any]:
        # A previous ambiguous acknowledgement is a non-idempotent transaction:
        # never issue another buy for this item until inventory/transaction state
        # has been reconciled outside this automatic path.
        ambiguous_prior = self.db.conn.execute(
            """
            SELECT 1 FROM knat_budget_log
            WHERE LOWER(item_name) = LOWER(?) AND status = 'ambiguous'
            LIMIT 1
            """,
            (str(item_name or "").strip(),),
        ).fetchone()
        if ambiguous_prior:
            return {"bought": False, "reason": "ambiguous_purchase_requires_reconciliation"}

        refusals = self.db.get_refused_purchase_count(item_name)
        if refusals >= max_refused:
            return {"bought": False, "reason": f"max_refusals_reached:{refusals}"}

        st = self.db.get_character_state()
        eff_copper, gold_before = self._effective_copper_and_gold(st)
        cost_copper = normalize_currency_to_copper(price, currency)
        floor_copper = max(0, int(gold_floor)) * 100
        charisma = st.get("charisma")
        if price > 0 and (eff_copper - cost_copper) < floor_copper:
            return {
                "bought": False,
                "reason": f"gold_floor_protected:{eff_copper}-{cost_copper}<{floor_copper}",
            }

        if shop_room_key and st.get("room_key") != shop_room_key:
            if mapper is not None and self.equipment is not None:
                arrived = await self.equipment._travel_to_room(shop_room_key, mapper=mapper)
                if not arrived:
                    return {"bought": False, "reason": "travel_failed"}
            else:
                path = (
                    find_shortest_path(
                        self.db,
                        st.get("room_key"),
                        shop_room_key,
                        avoid_dangerous=True,
                        char_level=self._char_level_for_path(st),
                        now_utc=self._now_utc(),
                    )
                    if st.get("room_key")
                    else None
                )
                if mapper is None or path is None:
                    return {"bought": False, "reason": "no_verified_path"}
                for d, nxt in path:
                    ok_m, _ = await mapper.step_move(d, expected_to_key=nxt)
                    if not ok_m:
                        return {"bought": False, "reason": "travel_failed"}

        try:
            res = await self.gate.send(f"buy {keyword}", cooldown_key=f"knat:buy:{keyword.lower()}:{refusals}")
        except FailedActionError as exc:
            self.db.record_knat_budget_entry(
                item_name=item_name,
                category=category,
                price=price,
                currency=currency,
                charisma_seen=charisma,
                gold_before=gold_before,
                gold_after=gold_before,
                status="refused",
                reason=str(exc),
            )
            return {"bought": False, "reason": str(exc)}

        joined = "\n".join(strip_ansi(l) for l in res.lines).lower()
        refused_phrases = ("cannot afford", "can't afford", "don't sell", "do not sell", "cannot carry", "too heavy", "not enough", "haven't got", "no such item")
        if res.outcome != "ok" or any(p in joined for p in refused_phrases):
            why = res.failure_reason or joined.strip() or res.outcome
            self.db.record_knat_budget_entry(
                item_name=item_name,
                category=category,
                price=price,
                currency=currency,
                charisma_seen=charisma,
                gold_before=gold_before,
                gold_after=gold_before,
                status="refused",
                reason=why,
            )
            return {"bought": False, "reason": why}

        if not response_confirms_item_handoff(
            res.lines or [], item_name, keyword, action="buy"
        ):
            why = "purchase_response_without_matching_item_handoff"
            self.db.record_knat_budget_entry(
                item_name=item_name,
                category=category,
                price=price,
                currency=currency,
                charisma_seen=charisma,
                gold_before=gold_before,
                gold_after=gold_before,
                status="ambiguous",
                reason=why,
            )
            return {"bought": False, "reason": "ambiguous_purchase_confirmation"}

        new_copper, gold_after = self._debit_funds(max(0, price), currency, inv_delta=1)
        self.db.record_knat_budget_entry(
            item_name=item_name,
            category=category,
            price=price,
            currency=currency,
            charisma_seen=charisma,
            gold_before=gold_before,
            gold_after=gold_after,
            status="purchased",
            reason="ok",
        )
        return {"bought": True, "gold_after": gold_after, "copper_after": new_copper, "price": price, "currency": currency}

    async def run_knat_shopping(
        self,
        *,
        mapper: Optional[Any] = None,
        gold_floor: Optional[int] = None,
        min_heal_stock: Optional[int] = None,
    ) -> dict[str, Any]:
        """Shop in Knat respecting gold floor & multi-currency, with verified bank withdraw fallback."""
        if self.supplies is not None:
            st_pre = self.db.get_character_state()
            if st_pre.get("gold") is None or st_pre.get("charisma") is None:
                await self.supplies.ensure_score_stats()

        eff_floor = int(gold_floor if gold_floor is not None else getattr(self.config, "knat_gold_floor", 50))
        eff_heals = int(min_heal_stock if min_heal_stock is not None else getattr(self.config, "knat_min_heal_stock", 5))
        max_refused = int(getattr(self.config, "knat_max_refused_attempts", 3))

        shop_rows = self._get_knat_shop_rows()
        purchased: list[dict[str, Any]] = []
        skipped: list[dict[str, Any]] = []
        bank_withdrawn_total = 0

        async def _purchase_with_bank_fallback(**kwargs: Any) -> dict[str, Any]:
            nonlocal bank_withdrawn_total
            res = await self._attempt_shop_purchase(**kwargs)
            reason = str(res.get("reason") or "")
            if not res.get("bought") and reason.startswith("gold_floor_protected:"):
                need_c = normalize_currency_to_copper(int(kwargs["price"]), str(kwargs["currency"]))
                bres = await self.ensure_bank_funds(need_c, mapper=mapper, gold_floor=eff_floor)
                if bres.get("ok") and int(bres.get("withdrawn_copper") or 0) > 0:
                    bank_withdrawn_total += int(bres["withdrawn_copper"])
                    res = await self._attempt_shop_purchase(**kwargs)
            return res

        # Priority 1: Heal scrolls first up to min_heal_stock
        heal_stock = self._current_heal_stock()
        heal_offers = [r for r in shop_rows if HEAL_ITEM_RE.search(str(r.get("item_name") or ""))]
        for offer in heal_offers:
            while heal_stock < eff_heals:
                kw = self.equipment.derive_item_keyword(offer["item_name"]) if self.equipment else offer["item_name"].split()[-1]
                res = await _purchase_with_bank_fallback(
                    item_name=offer["item_name"],
                    keyword=kw,
                    price=int(offer.get("price") or 0),
                    currency=str(offer.get("currency") or "gold"),
                    category="heal_scroll",
                    shop_room_key=offer.get("room_key"),
                    gold_floor=eff_floor,
                    max_refused=max_refused,
                    mapper=mapper,
                )
                if not res.get("bought"):
                    skipped.append({"item": offer["item_name"], "category": "heal_scroll", "reason": res.get("reason")})
                    break
                heal_stock += 1
                item_key = "scroll_wehesl" if "wehesl" in offer["item_name"].lower() else f"shop_{kw}"
                self.db.upsert_consumable(
                    item_key=item_key,
                    item_name=offer["item_name"],
                    keyword=kw,
                    item_type="scroll",
                    role="healing",
                    effects=["heal"],
                    count=heal_stock,
                    identified=True,
                    source_type="shop",
                    source_name=offer.get("shopkeeper"),
                    source_room_key=offer.get("room_key"),
                    price=int(offer.get("price") or 0),
                )
                purchased.append({"item": offer["item_name"], "category": "heal_scroll", "price": offer.get("price"), "currency": offer.get("currency") or "gold"})

        # Priority 2: Book of the lands / Book of Lands
        already_bought_book = bool(
            self.db.get_kv("book_of_the_lands_verified")
            or self.db.get_kv("book_of_the_lands_owned")
            or self.db.conn.execute(
                "SELECT 1 FROM knat_budget_log WHERE category = 'book_of_the_lands' AND status = 'purchased' LIMIT 1"
            ).fetchone()
        )
        if not already_bought_book:
            book_offer = next(
                (
                    r
                    for r in shop_rows
                    if "book of the lands" in str(r.get("item_name") or "").lower()
                    or "book of lands" in str(r.get("item_name") or "").lower()
                ),
                None,
            )
            if book_offer:
                res = await _purchase_with_bank_fallback(
                    item_name=book_offer["item_name"],
                    keyword="book",
                    price=int(book_offer.get("price") or 0),
                    currency=str(book_offer.get("currency") or "gold"),
                    category="book_of_the_lands",
                    shop_room_key=book_offer.get("room_key"),
                    gold_floor=eff_floor,
                    max_refused=max_refused,
                    mapper=mapper,
                )
                if res.get("bought"):
                    self.db.set_kv("book_of_the_lands_owned", True)
                    purchased.append({"item": book_offer["item_name"], "category": "book_of_the_lands", "price": book_offer.get("price"), "currency": book_offer.get("currency") or "gold"})
                    if self.supplies is not None:
                        await self.supplies.verify_book_of_the_lands_usage()
                else:
                    skipped.append({"item": book_offer["item_name"], "category": "book_of_the_lands", "reason": res.get("reason")})

        # Priority 3: Food & water
        food_offers = [r for r in shop_rows if FOOD_ITEM_RE.search(str(r.get("item_name") or ""))]
        water_offers = [r for r in shop_rows if WATER_ITEM_RE.search(str(r.get("item_name") or ""))]
        for cat_name, kv_flag, offers in (
            ("food", "knat_food_stocked", food_offers[:1]),
            ("water", "knat_water_stocked", water_offers[:1]),
        ):
            if bool(self.db.get_kv(kv_flag)):
                continue
            for offer in offers:
                kw = self.equipment.derive_item_keyword(offer["item_name"]) if self.equipment else offer["item_name"].split()[-1]
                res = await _purchase_with_bank_fallback(
                    item_name=offer["item_name"],
                    keyword=kw,
                    price=int(offer.get("price") or 0),
                    currency=str(offer.get("currency") or "gold"),
                    category=cat_name,
                    shop_room_key=offer.get("room_key"),
                    gold_floor=eff_floor,
                    max_refused=max_refused,
                    mapper=mapper,
                )
                if res.get("bought"):
                    self.db.set_kv(kv_flag, True)
                    purchased.append({"item": offer["item_name"], "category": cat_name, "price": offer.get("price"), "currency": offer.get("currency") or "gold"})
                else:
                    skipped.append({"item": offer["item_name"], "category": cat_name, "reason": res.get("reason")})

        # Priority 4: best_known_loadout upgrades. Preserve heal-stock priority when
        # a known heal source exists, but do not let a nonexistent heal shop block weapons/armor.
        if heal_stock < eff_heals and heal_offers:
            skipped.append({"item": "loadout_upgrades", "category": "loadout", "reason": f"heal_stock_{heal_stock}_below_{eff_heals}"})
        elif self.equipment is not None:
            st = self.db.get_character_state()
            loadout = self.equipment.best_known_loadout(
                st.get("class_name"), int(st.get("level") or 1), st.get("alignment")
            )
            equipped_by_slot = {
                g["slot"]: g for g in self.db.get_equipped_gear()
            }
            for slot, target_item in loadout.items():
                base_slot = slot[:-2] if slot.endswith("_2") else slot
                cur_eq = equipped_by_slot.get(slot) or equipped_by_slot.get(base_slot)
                if cur_eq and (
                    cur_eq.get("item_key") == target_item.get("item_key")
                    or float(cur_eq.get("score") or 0.0) >= float(target_item.get("score") or 0.0)
                ):
                    continue
                offer = next(
                    (r for r in shop_rows if str(r.get("item_name") or "").lower() == str(target_item.get("name") or "").lower()),
                    None,
                )
                if offer is None:
                    continue
                kw = self.equipment.derive_item_keyword(offer["item_name"])
                res = await _purchase_with_bank_fallback(
                    item_name=offer["item_name"],
                    keyword=kw,
                    price=int(offer.get("price") or 0),
                    currency=str(offer.get("currency") or "gold"),
                    category="loadout",
                    shop_room_key=offer.get("room_key"),
                    gold_floor=eff_floor,
                    max_refused=max_refused,
                    mapper=mapper,
                )
                if res.get("bought"):
                    await self.equipment.identify_item(kw, item_name_hint=offer["item_name"])
                    eq_res = await self.equipment.equip_if_upgrade(kw, target_item["item_key"], target_slot=slot)
                    purchased.append({
                        "item": offer["item_name"],
                        "category": "loadout",
                        "price": offer.get("price"),
                        "currency": offer.get("currency") or "gold",
                        "equipped": bool(eq_res.get("equipped")),
                    })
                else:
                    skipped.append({"item": offer["item_name"], "category": "loadout", "reason": res.get("reason")})

        self.write_knat_report()
        _, gold_after = self._effective_copper_and_gold()
        self.db.set_kv("knat_shopping_last_attempt_utc", self._now_utc())
        retryable_skips = [
            item for item in skipped
            if not str(item.get("reason") or "").startswith(("heal_stock_", "ambiguous_purchase"))
        ]
        self.db.set_kv("knat_shopping_done", not retryable_skips)
        return {
            "purchased": purchased,
            "skipped": skipped,
            "heal_stock": heal_stock,
            "gold_after": gold_after,
            "gold_floor": eff_floor,
            "bank_withdrawn_copper": bank_withdrawn_total,
        }

    # ------------------------------------------------------------------
    # Hub Services & `knat_report.txt`
    # ------------------------------------------------------------------
    def _is_pre_smithy_landmark_room(self, room_key: Optional[str]) -> bool:
        """Reject stale chest-room shop/Smithy entities unless an actual service NPC is visible."""
        if not room_key:
            return False
        room = self.db.conn.execute(
            "SELECT title, description, mobs_seen_json, raw_ansi_look FROM rooms WHERE room_key = ?",
            (str(room_key),),
        ).fetchone()
        if not room:
            return False
        title = str(room["title"] or "")
        desc = str(room["description"] or "")
        if not re.search(r"\bbefore\s+the\s+smithy\b", f"{title}\n{desc}", re.IGNORECASE):
            return False
        observed = f"{room['mobs_seen_json'] or ''}\n{room['raw_ansi_look'] or ''}"
        explicit_service = re.search(
            r"\b(?:gurg|cyclopean\s+blacksmith|blacksmith|weaponsmith|weapon\s+smith|"
            r"armourer|armorer|nestor|shopkeeper|merchant)\b",
            observed,
            re.IGNORECASE,
        )
        return explicit_service is None

    def _get_knat_shop_rows(self) -> list[dict[str, Any]]:
        """Return surveyed Knat shop stock, including entity-linked shops with imperfect area labels."""
        rows = self.db.conn.execute(
            """
            SELECT si.*, s.shopkeeper, s.room_key, s.area
            FROM shop_items si
            JOIN shops s ON s.shop_key = si.shop_key
            WHERE LOWER(COALESCE(s.area, '')) LIKE '%knat%'
               OR EXISTS (
                    SELECT 1
                    FROM knat_entities ke
                    WHERE ke.room_key = s.room_key
                      AND LOWER(ke.role) IN ('shop', 'nestor')
               )
            ORDER BY si.price ASC
            """
        ).fetchall()
        return [
            dict(row) for row in rows
            if not self._is_pre_smithy_landmark_room(row["room_key"])
        ]

    def needs_knat_shopping(self) -> bool:
        """Schedule the one-time Knat stock/loadout pass after shops have been surveyed."""
        if not bool(self.db.get_kv("knat_survey_done")):
            return False
        if bool(self.db.get_kv("knat_shopping_done")):
            return False
        last_attempt = self.db.get_kv("knat_shopping_last_attempt_utc")
        if last_attempt is not None and (self._now_utc() - float(last_attempt)) < 1800.0:
            return False
        return bool(self._get_knat_shop_rows())

    def needs_hub_service(self, player_state: Optional[dict[str, Any]] = None) -> Optional[dict[str, Any]]:
        """Check if planner should return to Knat hub for blacksmith repairs or bank deposit."""
        if self.survival is not None and self.survival.corpse_time_remaining() is not None:
            return None
        st = player_state or self.db.get_character_state()
        cur_room = st.get("room_key")

        char_lvl = self._char_level_for_path(st)
        now_utc = self._now_utc()
        if bool(self.db.get_kv("repair_needed")) and not self.is_service_backed_off("blacksmith"):
            bs_rm = self.get_knat_hub_room("blacksmith")
            if bs_rm and not self.gate.is_on_cooldown(f"knat:repair:{bs_rm}"):
                reachable = (
                    (not cur_room)
                    or cur_room == bs_rm
                    or find_shortest_path(
                        self.db,
                        cur_room,
                        bs_rm,
                        avoid_dangerous=True,
                        char_level=char_lvl,
                        now_utc=now_utc,
                    )
                    is not None
                )
                if reachable:
                    return {
                        "role": "blacksmith",
                        "room_key": bs_rm,
                        "reason": "Returning to Knat blacksmith for repairs",
                    }
        _, gold_now = self._effective_copper_and_gold(st)
        eff_floor = int(getattr(self.config, "knat_gold_floor", 50))
        if (
            bool(self.db.get_kv("knat_survey_done"))
            and gold_now >= max(200, eff_floor * 4)
            and not self.is_service_backed_off("bank")
        ):
            bank_ents = self.db.get_knat_entities("bank")
            if bank_ents and bank_ents[0].get("room_key"):
                b_rm = str(bank_ents[0]["room_key"])
                if not self.gate.is_on_cooldown(f"knat:deposit:{b_rm}"):
                    reachable = (
                        (not cur_room)
                        or cur_room == b_rm
                        or find_shortest_path(
                            self.db,
                            cur_room,
                            b_rm,
                            avoid_dangerous=True,
                            char_level=char_lvl,
                            now_utc=now_utc,
                        )
                        is not None
                    )
                    if reachable:
                        return {
                            "role": "bank",
                            "room_key": b_rm,
                            "reason": f"Returning to Knat bank to deposit excess gold ({gold_now}g)",
                        }
        return None

    def get_knat_hub_room(self, role: Optional[str] = None) -> Optional[str]:
        if role:
            ents = self.db.get_knat_entities(role)
            for e in ents:
                if e.get("room_key") and not self._is_pre_smithy_landmark_room(str(e["room_key"])):
                    return str(e["room_key"])
            # A role-specific lookup must never fall back to an arbitrary Knat
            # room; doing so can route repairs/sales to the chest landmark.
            return None
        rm = self.db.conn.execute(
            "SELECT room_key FROM rooms WHERE LOWER(area) = 'knat' AND dangerous = 0 ORDER BY is_quest_hub DESC, vnum ASC LIMIT 1"
        ).fetchone()
        return str(rm["room_key"]) if rm else None

    async def visit_knat_service(
        self,
        role: str,
        *,
        mapper: Optional[Any] = None,
        gold_floor: Optional[int] = None,
        action: Optional[str] = None,
        amount: Optional[int] = None,
        currency: str = "gold",
    ) -> dict[str, Any]:
        """Perform a hub action in Knat (`blacksmith` repair, `bank` balance/deposit/withdraw, `shop` sell)."""
        def _finish(res: dict[str, Any]) -> dict[str, Any]:
            if res.get("ok"):
                self._service_backoff_until.pop(role, None)
            else:
                self._service_backoff_until[role] = self._clock() + 120.0
            return res

        rm_key = self.get_knat_hub_room(role)
        if not rm_key:
            return _finish({"ok": False, "reason": f"knat_{role}_not_discovered"})
        st = self.db.get_character_state()
        if st.get("room_key") != rm_key:
            if mapper is None:
                return _finish({"ok": False, "reason": "no_mapper"})
            path = (
                find_shortest_path(
                    self.db,
                    st.get("room_key"),
                    rm_key,
                    avoid_dangerous=True,
                    char_level=self._char_level_for_path(st),
                    now_utc=self._now_utc(),
                )
                if st.get("room_key")
                else None
            )
            if not path:
                return _finish({"ok": False, "reason": f"no_verified_path_to_{rm_key}"})
            for d, nxt in path:
                ok_m, _ = await mapper.step_move(d, expected_to_key=nxt)
                if not ok_m:
                    return _finish({"ok": False, "reason": "travel_failed"})

        if role == "blacksmith":
            damaged_worn = self.db.get_kv("damaged_worn_items", []) or []
            if (
                damaged_worn
                and self.equipment is not None
                and hasattr(self.equipment, "repair_damaged_gear")
            ):
                rep_res = await self.equipment.repair_damaged_gear(room_key=rm_key)
                if rep_res.get("ok"):
                    self.db.set_kv("repair_needed", False)
                    self.db.set_kv("repair_severe", False)
                    return _finish({"ok": True, "role": "blacksmith", **rep_res})
                if rep_res.get("cant_afford") or int(rep_res.get("mended") or 0) > 0:
                    return _finish(
                        {
                            "ok": False,
                            "role": "blacksmith",
                            "repair_res": rep_res,
                            "retry_cooldown_sec": 600,
                        }
                    )
            try:
                res = await self.gate.send("repair all", cooldown_key=f"knat:repair:{rm_key}")
                joined = "\n".join(strip_ansi(l) for l in res.lines).lower()
                ok_rep = res.outcome == "ok" and bool(BLACKSMITH_REPAIR_CONFIRM_RE.search(joined))
                if ok_rep:
                    self.db.set_kv("repair_needed", False)
                    self.db.set_kv("repair_severe", False)
                    self.db.set_kv("damaged_worn_items", [])
                return _finish({"ok": ok_rep, "role": "blacksmith", "lines": res.lines})
            except FailedActionError as exc:
                return _finish({"ok": False, "role": "blacksmith", "reason": str(exc)})

        if role == "bank":
            helps = await self._ensure_bank_helps_read()
            eff_action = (action or "deposit").strip().lower()
            syntax_err_phrases = (
                "huh?",
                "what?",
                "how much",
                "deposit what",
                "withdraw what",
                "syntax",
                "usage:",
                "unknown command",
                "argle",
            )
            funds_err_phrases = (
                "don't have",
                "do not have",
                "not enough",
                "insufficient",
                "cannot carry",
                "can't carry",
                "account is empty",
            )

            if eff_action == "balance":
                if not self._is_bank_command_verified("balance", helps):
                    return _finish({"ok": False, "role": "bank", "action": "balance", "reason": "balance_unverified_by_help"})
                last_lines: list[str] = []
                last_reason = "balance_failed"
                for idx, b_cmd in enumerate(("balance", "bank balance")):
                    if hasattr(self.gate, "is_stopped") and self.gate.is_stopped():
                        return _finish({"ok": False, "role": "bank", "action": "balance", "reason": "stopped"})
                    try:
                        res = await self.gate.send(
                            b_cmd,
                            cooldown_key=f"knat:balance:{rm_key}:{idx}",
                            respect_cooldown=False if idx > 0 else True,
                        )
                        last_lines = res.lines or []
                        joined = "\n".join(strip_ansi(l) for l in last_lines).lower()
                        if res.outcome == "ok" and not any(p in joined for p in syntax_err_phrases):
                            bank_copper = self.parse_bank_balance_lines(last_lines)
                            return _finish({
                                "ok": True,
                                "role": "bank",
                                "action": "balance",
                                "command": b_cmd,
                                "bank_copper": bank_copper,
                                "bank_gold": (bank_copper // 100) if bank_copper is not None else None,
                                "lines": last_lines,
                            })
                        last_reason = res.failure_reason or joined.strip() or res.outcome
                        if not any(p in joined for p in syntax_err_phrases):
                            break
                    except FailedActionError as exc:
                        last_reason = str(exc)
                        if not any(p in last_reason.lower() for p in syntax_err_phrases):
                            break
                return _finish({"ok": False, "role": "bank", "action": "balance", "reason": last_reason, "lines": last_lines})

            if eff_action == "withdraw":
                if not self._is_bank_command_verified("withdraw", helps):
                    return _finish({"ok": False, "role": "bank", "action": "withdraw", "reason": "withdraw_unverified_by_help"})
                amt = int(amount or 0)
                if amt <= 0:
                    return _finish({"ok": False, "role": "bank", "action": "withdraw", "reason": "invalid_withdraw_amount"})
                cur_low = (currency or "gold").strip().lower()
                w_candidates = (
                    [f"withdraw {amt}", f"withdraw {amt} gold", f"withdraw {amt} coins"]
                    if cur_low == "gold"
                    else [f"withdraw {amt} {cur_low}", f"withdraw {amt}"]
                )
                last_lines = []
                last_reason = "withdraw_failed"
                for idx, w_cmd in enumerate(w_candidates):
                    if hasattr(self.gate, "is_stopped") and self.gate.is_stopped():
                        return _finish({"ok": False, "role": "bank", "action": "withdraw", "reason": "stopped"})
                    try:
                        res = await self.gate.send(
                            w_cmd,
                            cooldown_key=f"knat:withdraw:{rm_key}:{amt}:{cur_low}:{idx}",
                            respect_cooldown=False if idx > 0 else True,
                        )
                        last_lines = res.lines or []
                        joined = "\n".join(strip_ansi(l) for l in last_lines).lower()
                        if any(p in joined for p in funds_err_phrases):
                            return _finish({
                                "ok": False,
                                "role": "bank",
                                "action": "withdraw",
                                "reason": res.failure_reason or joined.strip() or res.outcome,
                                "lines": last_lines,
                            })
                        if res.outcome != "ok" or any(p in joined for p in syntax_err_phrases) or any(
                            p in joined for p in ("cannot", "can't", "invalid")
                        ):
                            last_reason = res.failure_reason or joined.strip() or res.outcome
                            if any(p in joined for p in syntax_err_phrases):
                                continue
                            return _finish({
                                "ok": False,
                                "role": "bank",
                                "action": "withdraw",
                                "reason": last_reason,
                                "lines": last_lines,
                            })
                        w_copper = normalize_currency_to_copper(amt, cur_low)
                        new_copper, new_gold = self._credit_funds(amt, cur_low)
                        bal_info = self.db.get_kv("bank_balance")
                        if isinstance(bal_info, dict) and bal_info.get("total_copper") is not None:
                            rem_bank = max(0, int(bal_info["total_copper"]) - w_copper)
                            self.db.set_kv("bank_balance", {"total_copper": rem_bank, "gold": rem_bank // 100, "updated_at": utc_now_iso()})
                        return _finish({
                            "ok": True,
                            "role": "bank",
                            "action": "withdraw",
                            "command": w_cmd,
                            "withdrawn": amt,
                            "currency": cur_low,
                            "withdrawn_copper": w_copper,
                            "gold_after": new_gold,
                            "copper_after": new_copper,
                            "lines": last_lines,
                        })
                    except FailedActionError as exc:
                        last_reason = str(exc)
                        if any(p in last_reason.lower() for p in syntax_err_phrases):
                            continue
                        return _finish({"ok": False, "role": "bank", "action": "withdraw", "reason": last_reason})
                return _finish({"ok": False, "role": "bank", "action": "withdraw", "reason": last_reason, "lines": last_lines})

            eff_floor = int(gold_floor if gold_floor is not None else getattr(self.config, "knat_gold_floor", 50))
            eff_copper, gold_now = self._effective_copper_and_gold()
            excess = int(amount) if amount is not None else max(0, (eff_copper // 100) - (eff_floor * 2))
            if excess <= 0:
                return _finish({"ok": True, "role": "bank", "action": "deposit", "deposited": 0, "reason": "below_deposit_threshold"})
            cur_low = (currency or "gold").strip().lower()
            dep_candidates = (
                [f"deposit {excess}", f"deposit {excess} gold", f"deposit {excess} coins"]
                if cur_low == "gold"
                else [f"deposit {excess} {cur_low}", f"deposit {excess}"]
            )
            if amount is None and eff_floor == 0 and "deposit all" not in dep_candidates:
                dep_candidates.append("deposit all")
            last_lines = []
            last_reason = "deposit_failed"
            for idx, d_cmd in enumerate(dep_candidates):
                if hasattr(self.gate, "is_stopped") and self.gate.is_stopped():
                    return _finish({"ok": False, "role": "bank", "action": "deposit", "reason": "stopped"})
                try:
                    res = await self.gate.send(
                        d_cmd,
                        cooldown_key=f"knat:deposit:{rm_key}:{idx}",
                        respect_cooldown=False if idx > 0 else True,
                    )
                    last_lines = res.lines or []
                    joined = "\n".join(strip_ansi(l) for l in last_lines).lower()
                    if any(p in joined for p in funds_err_phrases):
                        return _finish({"ok": False, "role": "bank", "action": "deposit", "reason": joined.strip(), "lines": last_lines})
                    if res.outcome == "ok" and not any(p in joined for p in syntax_err_phrases):
                        self._debit_funds(excess, cur_low)
                        bal_info = self.db.get_kv("bank_balance")
                        cur_bank = int(bal_info.get("total_copper") or 0) if isinstance(bal_info, dict) else 0
                        new_bank = cur_bank + normalize_currency_to_copper(excess, cur_low)
                        self.db.set_kv("bank_balance", {"total_copper": new_bank, "gold": new_bank // 100, "updated_at": utc_now_iso()})
                        return _finish({
                            "ok": True,
                            "role": "bank",
                            "action": "deposit",
                            "command": d_cmd,
                            "deposited": excess,
                            "currency": cur_low,
                            "lines": last_lines,
                        })
                    last_reason = res.failure_reason or joined.strip() or res.outcome
                    if not any(p in joined for p in syntax_err_phrases):
                        break
                except FailedActionError as exc:
                    last_reason = str(exc)
                    if not any(p in last_reason.lower() for p in syntax_err_phrases):
                        break
            return _finish({"ok": False, "role": "bank", "action": "deposit", "reason": last_reason, "lines": last_lines})

        return _finish({"ok": True, "role": role, "room_key": rm_key})

    async def execute_coin_conversion(
        self,
        *,
        mapper: Optional[Any] = None,
        min_keep_silver: int = 10,
        min_keep_copper: int = 50,
    ) -> dict[str, Any]:
        """Convert excess lower coins upward at a verified Knat bank/moneychanger if exchange help is verified."""
        breakdown = self.db.get_kv("currency_breakdown") or {}
        st = self.db.get_character_state()
        p_val = int(breakdown.get("platinum") or 0)
        g_val = int(breakdown.get("gold") or st.get("gold") or 0)
        s_val = int(breakdown.get("silver") or 0)
        c_val = int(breakdown.get("copper") or 0)
        plan = plan_coin_conversion(
            platinum=p_val,
            gold=g_val,
            silver=s_val,
            copper=c_val,
            min_keep_silver=min_keep_silver,
            min_keep_copper=min_keep_copper,
        )
        if not plan["needed"]:
            return {"ok": True, "converted": 0, "plan": plan, "reason": "no_conversion_needed"}

        bank_rm = self.get_knat_hub_room("bank")
        if not bank_rm:
            return {"ok": False, "converted": 0, "plan": plan, "reason": "no_verified_bank_room"}

        # Ensure `help exchange` or bank help confirms exchange syntax before issuing commands
        ex_help = self.db.get_help_topic_body("exchange") or self.db.get_help_topic_body("convert") or ""
        if not ex_help and not self.gate.is_on_cooldown("knat:help:exchange"):
            try:
                hres = await self.gate.send("help exchange", cooldown_key="knat:help:exchange")
                if hres.outcome == "ok" and hres.lines:
                    plain = "\n".join(strip_ansi(l) for l in hres.lines)
                    if plain.strip() and "no help on that word" not in plain.lower():
                        self.db.upsert_help_topic(
                            primary_keyword="EXCHANGE",
                            min_level=0,
                            aliases=["EXCHANGE"],
                            keywords_raw="EXCHANGE",
                            body_raw_ansi="\n".join(hres.lines),
                            body_plain=plain,
                        )
                        ex_help = plain
            except FailedActionError:
                pass
        if not ex_help or "no help on that word" in ex_help.lower():
            return {"ok": False, "converted": 0, "plan": plan, "reason": "exchange_unverified_by_help"}

        if st.get("room_key") != bank_rm:
            if mapper is None:
                return {"ok": False, "converted": 0, "plan": plan, "reason": "no_mapper"}
            path = find_shortest_path(
                self.db,
                st.get("room_key"),
                bank_rm,
                avoid_dangerous=True,
                char_level=self._char_level_for_path(st),
                now_utc=self._now_utc(),
            ) if st.get("room_key") else None
            if not path:
                return {"ok": False, "converted": 0, "plan": plan, "reason": "no_verified_path"}
            for d, nxt in path:
                ok_m, _ = await mapper.step_move(d, expected_to_key=nxt)
                if not ok_m:
                    return {"ok": False, "converted": 0, "plan": plan, "reason": "travel_failed"}

        converted_steps: list[dict[str, Any]] = []
        for idx, step in enumerate(plan["steps"]):
            if hasattr(self.gate, "is_stopped") and self.gate.is_stopped():
                break
            try:
                eres = await self.gate.send(
                    step["command"],
                    cooldown_key=f"knat:exchange:{idx}:{step['from']}:{step['to']}",
                    respect_cooldown=False,
                )
                if eres.outcome == "ok":
                    converted_steps.append(step)
            except FailedActionError:
                continue

        if converted_steps:
            self.db.set_kv(
                "currency_breakdown",
                {
                    **plan["after"],
                    "total_copper": plan["total_copper"],
                },
            )
        return {
            "ok": len(converted_steps) > 0,
            "converted": len(converted_steps),
            "steps_executed": converted_steps,
            "plan": plan,
        }

    def write_knat_report(self, path: Optional[str | Path] = None) -> Path:
        out = Path(path or getattr(self.config, "knat_report_path", "docs/knat_report.txt"))
        out.parent.mkdir(parents=True, exist_ok=True)

        shops = [
            dict(r)
            for r in self.db.conn.execute(
                "SELECT * FROM shops WHERE LOWER(COALESCE(area, 'knat')) = 'knat' ORDER BY shopkeeper ASC"
            ).fetchall()
        ]
        shop_items = [
            dict(r)
            for r in self.db.conn.execute(
                """
                SELECT si.*, s.shopkeeper, s.room_key
                FROM shop_items si
                JOIN shops s ON s.shop_key = si.shop_key
                WHERE LOWER(COALESCE(s.area, 'knat')) = 'knat'
                ORDER BY s.shopkeeper ASC, si.price ASC
                """
            ).fetchall()
        ]
        guard_items = [
            dict(r)
            for r in self.db.conn.execute(
                "SELECT name, wear_location, level, origin_mob FROM items WHERE source = 'Knat guard' ORDER BY name ASC"
            ).fetchall()
        ]
        entities = self.db.get_knat_entities()
        budget_logs = self.db.get_knat_budget_logs()
        total_spent = sum(int(b["price"] or 0) for b in budget_logs if b["status"] == "purchased")
        heal_stock = self._current_heal_stock()
        laws = self.db.get_kv("guard_laws_report") or {}

        lines: list[str] = [
            "Dawn of Demise Knat Town Survey & Hub Report",
            f"Allow Guard Hunting: {bool(getattr(self.config, 'allow_guard_hunting', False))}",
            f"Guard Laws Status: {laws.get('summary') or 'not yet read (`help laws` / `help guard`)'}",
            f"Current Heal Stock: {heal_stock} (min target: {getattr(self.config, 'knat_min_heal_stock', 5)})",
            f"Budget Spent: {total_spent} gold (gold floor: {getattr(self.config, 'knat_gold_floor', 50)})",
            "",
            f"== Knat Shops ({len(shops)}) ==",
        ]
        if not shops:
            lines.append("  (none recorded)")
        for sh in shops:
            lines.append(f"  {sh['shopkeeper']} @ {sh.get('room_key') or sh.get('room_vnum')}")

        lines.extend(["", f"== Notable Shop Items & Prices ({len(shop_items)}) =="])
        for it in shop_items[:30]:
            cha_str = f"CHA={it['charisma_seen']}" if it.get("charisma_seen") is not None else "CHA=?"
            lines.append(
                f"  [{it['shopkeeper']}] {it['item_name']} — {it['price']} {it['currency']} (Lv{it.get('level') or '?'}, {cha_str})"
            )

        lines.extend(["", f"== Knat Guards Equipment (source='Knat guard', {len(guard_items)}) =="])
        if not guard_items:
            lines.append("  (none recorded)")
        for gi in guard_items:
            lines.append(
                f"  {gi['name']} ({gi.get('wear_location') or '?'}) on {gi.get('origin_mob') or 'guard'}"
            )

        lines.extend(["", f"== Hub NPCs & Landmarks ({len(entities)}) =="])
        for ent in entities:
            lines.append(
                f"  [{ent['role']}] {ent['name']} @ {ent.get('room_key') or ent.get('room_vnum')} (mobile={bool(ent.get('is_mobile'))})"
            )

        lines.extend(["", f"== Budget Transactions & Refusals ({len(budget_logs)}) =="])
        for b in budget_logs[-20:]:
            lines.append(
                f"  [{b['status']}] {b['category']}: {b['item_name']} ({b['price']} {b['currency']}) — {b.get('reason') or ''}"
            )

        out.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return out
