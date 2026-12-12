"""Completionist Endgame Coordinator & Mastery Dashboard (Python 3.10+ stdlib only).

Tracks exact completion percentages in SQLite (`mastery_snapshots`, `bot_kv`) and
writes `docs/mastery_report.txt`:
- Character level vs max mortal level (plus Glory balance & verified `help glory` rules)
- `areas_explored`: % of known areas reached & % of rooms with 0 unverified safe frontiers
- `mobs_catalogued`: % of sighted mobs with consider_text, mob_level, `look <mob>`
  equipment inspected, and >= 3 kills logged for drop-table confidence
- `items_catalogued`: % of encountered items identified in `item_stats` (`identify_queue`)
- `shops_catalogued`: % of known shops with live `list` prices captured
- `quests_completed`: % of `quest_catalog` + clerk/other solvable quests completed
  (separating `needs_review` / unsolvable puzzles)
- `helps_and_commands`: % of `hlist` (`help_topics`) + `command_registry` verified

Also plans & executes safe completionist sweeps in endgame mode without breaking
any survival, readiness, alignment, or CommandGate safety rules.
"""

from __future__ import annotations

import json
import logging
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional

from dod_bot_pkg.combat import CombatEngine
from dod_bot_pkg.config import BotConfig
from dod_bot_pkg.db import BotDatabase
from dod_bot_pkg.hunting import EXCLUDED_NPC_ROLE_RE, clean_mob_name_from_presence, derive_mob_keywords
from dod_bot_pkg.mapper import CLERK_MOB_RE, find_shortest_path
from dod_bot_pkg.parser import strip_ansi

logger = logging.getLogger("dod_mastery")

DEFAULT_MAX_MORTAL_LEVEL = 100
DEFAULT_MOB_KILL_TARGET = 3
NON_COMBAT_GUARD_RE = re.compile(
    r"\b(?:cityguard|town\s+guard|royal\s+guard|guard|sentinel|watchman|keeper)\b",
    re.IGNORECASE,
)


def _extract_glory_rules_from_help(help_text: Optional[str]) -> list[str]:
    if not help_text:
        return []
    rules: list[str] = []
    for raw in strip_ansi(help_text).splitlines():
        line = raw.strip()
        if not line:
            continue
        low = line.lower()
        if any(
            tok in low
            for tok in ("glory", "syntax", "usage", "quest", "spend", "buy", "cost", "point")
        ):
            if line not in rules:
                rules.append(line)
    return rules[:12]


def _infer_max_mortal_level_from_help(db: BotDatabase, default_level: int = DEFAULT_MAX_MORTAL_LEVEL) -> int:
    for kw in ("levels", "level", "mortal", "immortal", "avatar", "hero"):
        body = db.get_help_topic_body(kw)
        if not body:
            continue
        plain = strip_ansi(body)
        m = re.search(
            r"(?:max(?:imum)?\s+mortal\s+level|mortal\s+cap|highest\s+mortal\s+level|levels?\s+1\s*(?:to|-)\s*)(\d{2,3})\b",
            plain,
            re.IGNORECASE,
        )
        if m:
            val = int(m.group(1))
            if 10 <= val <= 500:
                return val
    return int(default_level)


class MasteryCoordinator:
    """Computes live completionist metrics and coordinates safe endgame sweeps."""

    def __init__(
        self,
        db: BotDatabase,
        *,
        config: Optional[BotConfig] = None,
        report_path: Optional[str | Path] = None,
        max_mortal_level: Optional[int] = None,
        mob_kill_target: int = DEFAULT_MOB_KILL_TARGET,
        area_readiness: Optional[Any] = None,
        catalogue: Optional[Any] = None,
        equipment: Optional[Any] = None,
        quests: Optional[Any] = None,
        hunting: Optional[Any] = None,
        bosses: Optional[Any] = None,
        skills: Optional[Any] = None,
        combat: Optional[Any] = None,
        survival: Optional[Any] = None,
        mapper: Optional[Any] = None,
        knat_survey: Optional[Any] = None,
        supervisor: Optional[Any] = None,
        gate: Optional[Any] = None,
        clock: Optional[Callable[[], float]] = None,
    ) -> None:
        self.db = db
        self.config = config or BotConfig()
        self.report_path = Path(report_path or self.config.mastery_report_path)
        self.max_mortal_level = int(
            max_mortal_level
            if max_mortal_level is not None
            else getattr(self.config, "max_mortal_level", DEFAULT_MAX_MORTAL_LEVEL)
        )
        self.mob_kill_target = max(1, int(mob_kill_target))
        self.area_readiness = area_readiness
        self.catalogue = catalogue
        self.equipment = equipment
        self.quests = quests
        self.hunting = hunting
        self.bosses = bosses
        self.skills = skills
        self.combat = combat
        self.survival = survival
        self.mapper = mapper
        self.knat_survey = knat_survey
        self.supervisor = supervisor
        self.gate = gate or (getattr(catalogue, "gate", None) if catalogue is not None else None)
        self._clock = clock or time.monotonic

    # ------------------------------------------------------------------
    # 1. Live Mastery Coverage Metrics & SQLite / Report Output
    # ------------------------------------------------------------------
    def _effective_max_mortal_level(self) -> int:
        return _infer_max_mortal_level_from_help(self.db, self.max_mortal_level)

    def _is_identify_capable(self) -> bool:
        if self.equipment is not None and hasattr(self.equipment, "is_identify_capable"):
            try:
                return bool(self.equipment.is_identify_capable())
            except Exception:
                pass
        if self.catalogue is not None and hasattr(self.catalogue, "is_identify_capable"):
            try:
                return bool(self.catalogue.is_identify_capable())
            except Exception:
                pass
        st = self.db.get_character_state()
        cls = st.get("class_name")
        lvl = int(st.get("level") or 1)
        if cls and self.db.character_has_usable_skill(
            cls, "identify", lvl, char_name=st.get("char_name")
        ):
            return True
        return bool(self.db.get_kv("book_of_the_lands_verified"))

    def compute_mastery_metrics(self) -> dict[str, Any]:
        st = self.db.get_character_state()
        level = int(st.get("level") or 1)
        max_mortal = self._effective_max_mortal_level()
        glory = int(st.get("glory") or 0)
        glory_help = self.db.get_help_topic_body("glory")
        glory_rules = _extract_glory_rules_from_help(glory_help)

        # 1) areas_explored (% known areas reached + % rooms with 0 unverified safe frontiers)
        known_area_rows = self.db.conn.execute(
            "SELECT DISTINCT name FROM areas WHERE name IS NOT NULL AND TRIM(name) != ''"
        ).fetchall()
        known_areas = {str(r["name"]).strip().lower(): str(r["name"]).strip() for r in known_area_rows}
        if not known_areas:
            rm_area_rows = self.db.conn.execute(
                "SELECT DISTINCT area FROM rooms WHERE area IS NOT NULL AND TRIM(area) != '' AND LOWER(area) != 'unknown area'"
            ).fetchall()
            known_areas = {str(r["area"]).strip().lower(): str(r["area"]).strip() for r in rm_area_rows}

        visited_area_rows = self.db.conn.execute(
            "SELECT DISTINCT area FROM rooms WHERE visited = 1 AND area IS NOT NULL AND TRIM(area) != ''"
        ).fetchall()
        visited_areas_low = {str(r["area"]).strip().lower() for r in visited_area_rows}
        areas_total = len(known_areas)
        areas_reached = sum(1 for a_low in known_areas if a_low in visited_areas_low)
        areas_explored_pct = round((100.0 * areas_reached / areas_total), 2) if areas_total > 0 else 0.0

        all_rooms = self.db.conn.execute("SELECT room_key, area, visited, dangerous FROM rooms").fetchall()
        rooms_total = len(all_rooms)
        safe_frontiers = self.db.get_unexplored_frontiers()
        frontier_room_keys = {str(fr["room_key"]) for fr in safe_frontiers}
        rooms_frontier_clear = sum(1 for r in all_rooms if str(r["room_key"]) not in frontier_room_keys)
        rooms_frontier_clear_pct = (
            round((100.0 * rooms_frontier_clear / rooms_total), 2) if rooms_total > 0 else 0.0
        )

        # 2) mobs_catalogued (consider_text + mob_level + look <mob> equipment + >= 3 kills)
        mob_rows = [dict(r) for r in self.db.conn.execute("SELECT * FROM mobs").fetchall()]
        mob_by_low: dict[str, dict[str, Any]] = {
            str(m["name"]).strip().lower(): m for m in mob_rows if str(m.get("name") or "").strip()
        }
        # Include any mob_spawns missing from mobs table
        for sr in self.db.conn.execute("SELECT DISTINCT mob_name FROM mob_spawns").fetchall():
            mname = str(sr["mob_name"] or "").strip()
            if mname and mname.lower() not in mob_by_low:
                mob_by_low[mname.lower()] = {
                    "name": mname,
                    "consider_text": None,
                    "mob_level": None,
                    "equipment_inspected": 0,
                }

        equip_mobs_low = {
            str(r["origin_mob"]).strip().lower()
            for r in self.db.conn.execute(
                "SELECT DISTINCT origin_mob FROM items WHERE source = 'mob_equipment' AND origin_mob IS NOT NULL"
            ).fetchall()
            if str(r["origin_mob"] or "").strip()
        }
        kills_by_mob: dict[str, int] = {}
        for kr in self.db.conn.execute(
            "SELECT mob_name, COUNT(*) AS c FROM kill_history GROUP BY LOWER(mob_name)"
        ).fetchall():
            mlow = str(kr["mob_name"] or "").strip().lower()
            if mlow:
                kills_by_mob[mlow] = kills_by_mob.get(mlow, 0) + int(kr["c"] or 0)

        mobs_total = len(mob_by_low)
        mobs_with_consider = 0
        mobs_with_level = 0
        mobs_with_eq = 0
        mobs_with_3kills = 0
        mobs_catalogued = 0
        for mlow, mdata in mob_by_low.items():
            has_consider = bool(str(mdata.get("consider_text") or "").strip())
            has_lvl = mdata.get("mob_level") is not None
            has_eq = bool(int(mdata.get("equipment_inspected") or 0)) or (mlow in equip_mobs_low)
            has_3k = kills_by_mob.get(mlow, 0) >= self.mob_kill_target
            if has_consider:
                mobs_with_consider += 1
            if has_lvl:
                mobs_with_level += 1
            if has_eq:
                mobs_with_eq += 1
            if has_3k:
                mobs_with_3kills += 1
            if has_consider and has_lvl and has_eq and has_3k:
                mobs_catalogued += 1
        mobs_catalogued_pct = round((100.0 * mobs_catalogued / mobs_total), 2) if mobs_total > 0 else 0.0

        # 3) items_catalogued (% encountered items identified in item_stats)
        items_total_row = self.db.conn.execute("SELECT COUNT(*) AS c FROM items").fetchone()
        items_total = int(items_total_row["c"]) if items_total_row else 0
        items_cat_row = self.db.conn.execute(
            """
            SELECT COUNT(DISTINCT i.item_key) AS c
            FROM items i
            JOIN item_stats s ON s.item_key = i.item_key
            """
        ).fetchone()
        items_catalogued = int(items_cat_row["c"]) if items_cat_row else 0
        items_catalogued_pct = (
            round((100.0 * items_catalogued / items_total), 2) if items_total > 0 else 0.0
        )
        id_q_row = self.db.conn.execute(
            "SELECT COUNT(*) AS c FROM identify_queue WHERE status = 'pending'"
        ).fetchone()
        identify_queue_pending = int(id_q_row["c"]) if id_q_row else 0

        # 4) shops_catalogued (% known shops with live list prices captured)
        shop_rows = [dict(r) for r in self.db.conn.execute("SELECT * FROM shops").fetchall()]
        shops_total = len(shop_rows)
        shop_item_counts: dict[str, int] = {}
        for sir in self.db.conn.execute(
            "SELECT shop_key, COUNT(*) AS c FROM shop_items GROUP BY shop_key"
        ).fetchall():
            shop_item_counts[str(sir["shop_key"])] = int(sir["c"] or 0)
        shops_catalogued = sum(
            1
            for s in shop_rows
            if bool(str(s.get("raw_list_text") or "").strip())
            or shop_item_counts.get(str(s.get("shop_key") or ""), 0) > 0
        )
        shops_catalogued_pct = (
            round((100.0 * shops_catalogued / shops_total), 2) if shops_total > 0 else 0.0
        )

        # 5) quests_completed (% quest_catalog + clerk/solvable quests completed; separate needs_review)
        catalog_rows = [dict(r) for r in self.db.conn.execute("SELECT * FROM quest_catalog").fetchall()]
        quest_rows = [dict(r) for r in self.db.conn.execute("SELECT * FROM quests").fetchall()]
        completed_quest_keys: set[str] = set()
        for q in quest_rows:
            if str(q.get("status") or "").lower() == "completed":
                completed_quest_keys.add(str(q.get("name") or "").strip().lower())
                if q.get("target_area"):
                    completed_quest_keys.add(str(q["target_area"]).strip().lower())
                try:
                    req = json.loads(q.get("requirements_json") or "{}")
                    if isinstance(req, dict) and req.get("catalog_keyword"):
                        completed_quest_keys.add(str(req["catalog_keyword"]).strip().lower())
                except Exception:
                    pass

        catalog_title_kw_set: set[str] = set()
        catalog_solvable = 0
        catalog_completed = 0
        catalog_needs_review = 0
        for cq in catalog_rows:
            t_low = str(cq.get("title") or "").strip().lower()
            k_low = str(cq.get("keyword") or "").strip().lower()
            if t_low:
                catalog_title_kw_set.add(t_low)
            if k_low:
                catalog_title_kw_set.add(k_low)
            solvable = int(cq.get("puzzle_solvable", 1)) == 1 and int(cq.get("needs_review") or 0) == 0
            if not solvable:
                catalog_needs_review += 1
                continue
            catalog_solvable += 1
            if (t_low and t_low in completed_quest_keys) or (k_low and k_low in completed_quest_keys):
                catalog_completed += 1

        extra_solvable = 0
        extra_completed = 0
        extra_needs_review = 0
        for q in quest_rows:
            qname_low = str(q.get("name") or "").strip().lower()
            try:
                req = json.loads(q.get("requirements_json") or "{}")
                ck = str(req.get("catalog_keyword") or "").strip().lower() if isinstance(req, dict) else ""
            except Exception:
                ck = ""
            if qname_low in catalog_title_kw_set or (ck and ck in catalog_title_kw_set):
                continue
            qstatus = str(q.get("status") or "pending").lower()
            if qstatus == "needs_review" or int(q.get("needs_review") or 0) == 1:
                extra_needs_review += 1
                continue
            extra_solvable += 1
            if qstatus == "completed":
                extra_completed += 1

        quests_solvable_total = catalog_solvable + extra_solvable
        quests_completed = catalog_completed + extra_completed
        quests_needs_review = catalog_needs_review + extra_needs_review
        quests_completed_pct = (
            round((100.0 * quests_completed / quests_solvable_total), 2)
            if quests_solvable_total > 0
            else 0.0
        )

        # 6) helps_and_commands (% of hlist / help_topics + command_registry verified)
        ht_total_row = self.db.conn.execute("SELECT COUNT(*) AS c FROM help_topics").fetchone()
        ht_ver_row = self.db.conn.execute(
            "SELECT COUNT(*) AS c FROM help_topics WHERE body_plain IS NOT NULL AND TRIM(body_plain) != ''"
        ).fetchone()
        cmd_total_row = self.db.conn.execute("SELECT COUNT(*) AS c FROM command_registry").fetchone()
        cmd_ver_row = self.db.conn.execute(
            "SELECT COUNT(*) AS c FROM command_registry WHERE help_verified = 1"
        ).fetchone()
        help_topics_total = int(ht_total_row["c"]) if ht_total_row else 0
        help_topics_verified = int(ht_ver_row["c"]) if ht_ver_row else 0
        commands_total = int(cmd_total_row["c"]) if cmd_total_row else 0
        commands_verified = int(cmd_ver_row["c"]) if cmd_ver_row else 0
        helps_commands_total = help_topics_total + commands_total
        helps_commands_verified = help_topics_verified + commands_verified
        helps_and_commands_pct = (
            round((100.0 * helps_commands_verified / helps_commands_total), 2)
            if helps_commands_total > 0
            else 0.0
        )

        axis_pcts = [
            areas_explored_pct,
            rooms_frontier_clear_pct,
            mobs_catalogued_pct,
            items_catalogued_pct,
            shops_catalogued_pct,
            quests_completed_pct,
            helps_and_commands_pct,
        ]
        overall_mastery_pct = round(sum(axis_pcts) / len(axis_pcts), 2)

        return {
            "char_name": st.get("char_name"),
            "class_name": st.get("class_name"),
            "level": level,
            "max_mortal_level": max_mortal,
            "at_max_mortal_level": level >= max_mortal,
            "level_progress_pct": round(min(100.0, 100.0 * level / max(1, max_mortal)), 2),
            "glory": glory,
            "glory_help_present": bool(glory_help),
            "glory_rules": glory_rules,
            "areas_total": areas_total,
            "areas_reached": areas_reached,
            "areas_explored_pct": areas_explored_pct,
            "rooms_total": rooms_total,
            "rooms_frontier_clear": rooms_frontier_clear,
            "rooms_unverified_safe_frontiers": len(safe_frontiers),
            "rooms_frontier_clear_pct": rooms_frontier_clear_pct,
            "mobs_total": mobs_total,
            "mobs_with_consider": mobs_with_consider,
            "mobs_with_level": mobs_with_level,
            "mobs_with_equipment_inspected": mobs_with_eq,
            "mobs_with_3plus_kills": mobs_with_3kills,
            "mobs_catalogued": mobs_catalogued,
            "mobs_catalogued_pct": mobs_catalogued_pct,
            "items_total": items_total,
            "items_catalogued": items_catalogued,
            "items_catalogued_pct": items_catalogued_pct,
            "identify_queue_pending": identify_queue_pending,
            "shops_total": shops_total,
            "shops_catalogued": shops_catalogued,
            "shops_catalogued_pct": shops_catalogued_pct,
            "quests_solvable_total": quests_solvable_total,
            "quests_completed": quests_completed,
            "quests_needs_review": quests_needs_review,
            "quests_completed_pct": quests_completed_pct,
            "help_topics_total": help_topics_total,
            "help_topics_verified": help_topics_verified,
            "commands_total": commands_total,
            "commands_verified": commands_verified,
            "helps_commands_total": helps_commands_total,
            "helps_commands_verified": helps_commands_verified,
            "helps_and_commands_pct": helps_and_commands_pct,
            "overall_mastery_pct": overall_mastery_pct,
        }

    def record_snapshot(self) -> dict[str, Any]:
        metrics = self.compute_mastery_metrics()
        snap_id = self.db.insert_mastery_snapshot(metrics)
        self.db.set_kv("mastery_metrics", metrics)
        return {"snapshot_id": snap_id, "metrics": metrics}

    def build_mastery_report_text(self) -> str:
        m = self.compute_mastery_metrics()
        ts = datetime.now(timezone.utc).isoformat()
        lines: list[str] = [
            "=== Dawn of Demise Bot — Completionist Mastery Report ===",
            f"Timestamp: {ts}",
            f"Character: {m.get('char_name') or 'Unknown'} ({m.get('class_name') or 'Unknown'})",
            f"Level: {m['level']} / {m['max_mortal_level']} ({m['level_progress_pct']:.1f}% max mortal) | Max Mortal Reached: {m['at_max_mortal_level']}",
            f"Glory Balance: {m['glory']}",
        ]
        if m["glory_rules"]:
            lines.append("Glory Rules (`help glory`):")
            for gr in m["glory_rules"]:
                lines.append(f"  - {gr}")
        else:
            lines.append("Glory Rules (`help glory`): (not yet captured)")

        lines.extend(
            [
                "",
                f"Overall Mastery Coverage: {m['overall_mastery_pct']:.2f}%",
                f"  areas_explored: {m['areas_explored_pct']:.2f}% ({m['areas_reached']}/{m['areas_total']} known areas reached) | rooms_frontier_clear: {m['rooms_frontier_clear_pct']:.2f}% ({m['rooms_frontier_clear']}/{m['rooms_total']} rooms with 0 unverified safe frontiers; pending_safe_frontiers={m['rooms_unverified_safe_frontiers']})",
                f"  mobs_catalogued: {m['mobs_catalogued_pct']:.2f}% ({m['mobs_catalogued']}/{m['mobs_total']} full; consider={m['mobs_with_consider']}, mob_level={m['mobs_with_level']}, look_eq={m['mobs_with_equipment_inspected']}, 3plus_kills={m['mobs_with_3plus_kills']})",
                f"  items_catalogued: {m['items_catalogued_pct']:.2f}% ({m['items_catalogued']}/{m['items_total']} in item_stats; identify_queue_pending={m['identify_queue_pending']})",
                f"  shops_catalogued: {m['shops_catalogued_pct']:.2f}% ({m['shops_catalogued']}/{m['shops_total']} shops with live list prices)",
                f"  quests_completed: {m['quests_completed_pct']:.2f}% ({m['quests_completed']}/{m['quests_solvable_total']} solvable completed; needs_review_or_unsolvable={m['quests_needs_review']})",
                f"  helps_and_commands: {m['helps_and_commands_pct']:.2f}% ({m['helps_commands_verified']}/{m['helps_commands_total']} verified; helps={m['help_topics_verified']}/{m['help_topics_total']}, commands={m['commands_verified']}/{m['commands_total']})",
            ]
        )
        return "\n".join(lines) + "\n"

    def write_mastery_report(self, path: Optional[str | Path] = None) -> Path:
        self.record_snapshot()
        target = Path(path) if path is not None else self.report_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(self.build_mastery_report_text(), encoding="utf-8")
        return target

    # ------------------------------------------------------------------
    # 2. Completionist Candidate Selection & Safety Filters
    # ------------------------------------------------------------------
    def _is_on_cooldown(self, key: str) -> bool:
        return bool(self.gate is not None and self.gate.is_on_cooldown(key))

    def _is_mob_safe_for_completionist(
        self,
        mob_name: str,
        player_state: dict[str, Any],
        *,
        room_key: Optional[str] = None,
        area: Optional[str] = None,
    ) -> bool:
        clean = clean_mob_name_from_presence(mob_name)
        if not clean:
            return False
        low = clean.lower()
        if EXCLUDED_NPC_ROLE_RE.search(low) or CLERK_MOB_RE.search(low) or "hilorex" in low:
            return False
        if NON_COMBAT_GUARD_RE.search(low):
            if self.knat_survey is not None and hasattr(self.knat_survey, "can_attack_guard"):
                if not self.knat_survey.can_attack_guard()[0]:
                    return False
            else:
                return False
        if self.supervisor is not None and self.supervisor.is_task_blacklisted(f"hunt:{low}"):
            return False
        if self.hunting is not None:
            excl, _ = self.hunting.is_excluded_mob(clean, player_state, room_key=room_key)
            if excl:
                return False
        # Verify room & area safety
        if room_key:
            rm = self.db.get_room(room_key)
            if rm and (int(rm.get("dangerous") or 0) == 1 or int(rm.get("aggro_on_entry") or 0) == 1):
                return False
            area = area or (rm.get("area") if rm else None)
        if area and self.area_readiness is not None:
            rep = self.area_readiness.evaluate_area_for_mapping(area)
            if not rep.safe:
                return False
        # Respect boss readiness if danger stats exist
        if self.bosses is not None:
            danger = self.bosses.compute_mob_danger(clean, area=area, room_key=room_key)
            if danger.is_boss_or_hard or danger.far_stronger:
                rd = self.bosses.check_readiness(clean, target_room_key=room_key)
                if not rd.get("ready"):
                    return False
        # Exclude shopkeepers / quest givers recorded in DB
        if self.db.conn.execute(
            "SELECT 1 FROM shops WHERE LOWER(shopkeeper) = LOWER(?) LIMIT 1", (clean,)
        ).fetchone():
            return False
        if self.db.conn.execute(
            "SELECT 1 FROM quest_givers WHERE LOWER(mob_name) = LOWER(?) LIMIT 1", (clean,)
        ).fetchone():
            return False
        return True

    def find_uninspected_mob_target(
        self, player_state: dict[str, Any]
    ) -> Optional[dict[str, Any]]:
        """Find a mob in current or reachable visited safe rooms needing consider or `look <mob>`."""
        cur_key = player_state.get("room_key")
        char_lvl = int(player_state["level"]) if player_state.get("level") is not None else None

        visited_safe_rooms = [
            dict(r)
            for r in self.db.conn.execute(
                """
                SELECT room_key, title, area, mobs_seen_json
                FROM rooms
                WHERE visited = 1 AND dangerous = 0 AND aggro_on_entry = 0
                ORDER BY CASE WHEN room_key = ? THEN 0 ELSE 1 END, vnum ASC
                """,
                (cur_key or "",),
            ).fetchall()
        ]
        # Build room -> mob_names mapping combining mobs_seen_json and mob_spawns
        spawns_by_room: dict[str, list[str]] = {}
        for sr in self.db.conn.execute("SELECT room_key, mob_name FROM mob_spawns ORDER BY seen_count DESC").fetchall():
            spawns_by_room.setdefault(str(sr["room_key"]), []).append(str(sr["mob_name"]))

        mobs_table = {
            str(m["name"]).strip().lower(): dict(m)
            for m in self.db.conn.execute("SELECT * FROM mobs").fetchall()
        }
        eq_mobs = {
            str(r["origin_mob"]).strip().lower()
            for r in self.db.conn.execute(
                "SELECT DISTINCT origin_mob FROM items WHERE source = 'mob_equipment' AND origin_mob IS NOT NULL"
            ).fetchall()
            if str(r["origin_mob"] or "").strip()
        }

        best: Optional[dict[str, Any]] = None
        for rm in visited_safe_rooms:
            rk = str(rm["room_key"])
            if self.area_readiness is not None and rm.get("area"):
                if not self.area_readiness.evaluate_area_for_mapping(str(rm["area"])).safe:
                    continue
            candidates: list[str] = []
            try:
                raw_mobs = json.loads(rm.get("mobs_seen_json") or "[]")
                if isinstance(raw_mobs, list):
                    for x in raw_mobs:
                        cx = clean_mob_name_from_presence(str(x))
                        if cx and cx not in candidates:
                            candidates.append(cx)
            except Exception:
                pass
            for sx in spawns_by_room.get(rk, []):
                cx = clean_mob_name_from_presence(sx)
                if cx and cx not in candidates:
                    candidates.append(cx)

            for mname in candidates:
                mlow = mname.lower()
                mrow = mobs_table.get(mlow)
                needs_consider = not (mrow and str(mrow.get("consider_text") or "").strip())
                needs_equip = not (
                    (mrow and int(mrow.get("equipment_inspected") or 0) == 1)
                    or (mlow in eq_mobs)
                )
                if not (needs_consider or needs_equip):
                    continue
                kws = derive_mob_keywords(mname)
                kw = kws[0] if kws else CombatEngine._keyword_from_mob(mname)
                if self._is_on_cooldown(f"mastery:inspect:{rk}:{mlow}"):
                    continue
                consider_avail = needs_consider and not self._is_on_cooldown(f"catalogue:consider:{kw.lower()}")
                equip_avail = needs_equip and not self._is_on_cooldown(f"catalogue:look_mob:{kw.lower()}")
                if not (consider_avail or equip_avail):
                    continue

                if cur_key and rk != cur_key:
                    path = find_shortest_path(
                        self.db,
                        cur_key,
                        rk,
                        avoid_dangerous=True,
                        char_level=char_lvl,
                    )
                    if path is None:
                        continue
                else:
                    path = []
                cand = {
                    "room_key": rk,
                    "area": rm.get("area"),
                    "mob_name": mname,
                    "keyword": kw,
                    "needs_consider": consider_avail,
                    "needs_equipment": equip_avail,
                    "path": path,
                    "path_len": len(path),
                }
                if best is None or cand["path_len"] < best["path_len"]:
                    best = cand
                    if best["path_len"] == 0:
                        return best
        return best

    def find_uncatalogued_shop_target(
        self, player_state: dict[str, Any]
    ) -> Optional[dict[str, Any]]:
        """Find a reachable shop missing live `list` prices."""
        cur_key = player_state.get("room_key")
        char_lvl = int(player_state["level"]) if player_state.get("level") is not None else None
        shop_rows = [dict(r) for r in self.db.conn.execute("SELECT * FROM shops").fetchall()]
        shop_item_counts: dict[str, int] = {}
        for sir in self.db.conn.execute(
            "SELECT shop_key, COUNT(*) AS c FROM shop_items GROUP BY shop_key"
        ).fetchall():
            shop_item_counts[str(sir["shop_key"])] = int(sir["c"] or 0)

        best: Optional[dict[str, Any]] = None
        for sr in shop_rows:
            skey = str(sr["shop_key"])
            if str(sr.get("raw_list_text") or "").strip() or shop_item_counts.get(skey, 0) > 0:
                continue
            rk = sr.get("room_key")
            skeeper = str(sr.get("shopkeeper") or "")
            if not rk or not skeeper:
                continue
            if self._is_on_cooldown(f"catalogue:shop:{rk}:{skeeper}"):
                continue
            rm = self.db.get_room(str(rk))
            if rm and (int(rm.get("dangerous") or 0) == 1 or int(rm.get("aggro_on_entry") or 0) == 1):
                continue
            if cur_key and rk != cur_key:
                path = find_shortest_path(
                    self.db, cur_key, str(rk), avoid_dangerous=True, char_level=char_lvl
                )
                if path is None:
                    continue
            else:
                path = []
            cand = {
                "shop_key": skey,
                "shopkeeper": skeeper,
                "room_key": str(rk),
                "area": sr.get("area") or (rm.get("area") if rm else None),
                "path": path,
                "path_len": len(path),
            }
            if best is None or cand["path_len"] < best["path_len"]:
                best = cand
                if best["path_len"] == 0:
                    return best
        return best

    def find_safe_drop_farm_target(
        self, player_state: dict[str, Any]
    ) -> Optional[dict[str, Any]]:
        """Find a safe non-guard, non-shopkeeper mob with < 3 kills logged in `kill_history`."""
        cur_key = player_state.get("room_key")
        char_lvl = int(player_state["level"]) if player_state.get("level") is not None else None
        kills_by_mob: dict[str, int] = {}
        for kr in self.db.conn.execute(
            "SELECT mob_name, COUNT(*) AS c FROM kill_history GROUP BY LOWER(mob_name)"
        ).fetchall():
            kills_by_mob[str(kr["mob_name"]).strip().lower()] = int(kr["c"] or 0)

        rows = self.db.conn.execute(
            """
            SELECT ms.mob_name, ms.room_key, ms.area, r.visited, r.dangerous, r.aggro_on_entry
            FROM mob_spawns ms
            JOIN rooms r ON r.room_key = ms.room_key
            WHERE r.visited = 1 AND r.dangerous = 0 AND r.aggro_on_entry = 0
            ORDER BY CASE WHEN ms.room_key = ? THEN 0 ELSE 1 END, ms.seen_count DESC
            """,
            (cur_key or "",),
        ).fetchall()

        best: Optional[dict[str, Any]] = None
        for r in rows:
            mname = str(r["mob_name"]).strip()
            rk = str(r["room_key"])
            area = str(r["area"] or "")
            kills_done = kills_by_mob.get(mname.lower(), 0)
            if kills_done >= self.mob_kill_target:
                continue
            if not self._is_mob_safe_for_completionist(mname, player_state, room_key=rk, area=area):
                continue
            kws = derive_mob_keywords(mname)
            kw = kws[0] if kws else CombatEngine._keyword_from_mob(mname)
            if self._is_on_cooldown(f"mastery:farm:{rk}:{mname.lower()}"):
                continue
            if cur_key and rk != cur_key:
                path = find_shortest_path(
                    self.db, cur_key, rk, avoid_dangerous=True, char_level=char_lvl
                )
                if path is None:
                    continue
            else:
                path = []
            cand = {
                "mob_name": mname,
                "keyword": kw,
                "room_key": rk,
                "area": area,
                "kills_done": kills_done,
                "kills_needed": self.mob_kill_target - kills_done,
                "path": path,
                "path_len": len(path),
            }
            if best is None or (cand["path_len"], cand["kills_done"]) < (best["path_len"], best["kills_done"]):
                best = cand
                if best["path_len"] == 0:
                    return best
        return best

    def is_endgame_mode(self, player_state: dict[str, Any]) -> bool:
        level = int(player_state.get("level") or 1)
        if level >= self._effective_max_mortal_level():
            return True
        return bool(self.db.get_kv("mastery_endgame_enabled"))

    def choose_next_completionist_task(
        self, player_state: dict[str, Any]
    ) -> Optional[dict[str, Any]]:
        """Choose the next safe completionist sweep task without breaking safety/readiness gates."""
        if self.survival is not None and self.survival.corpse_time_remaining() is not None:
            return None

        # 1. Questing FIRST in endgame/mastery mode:
        #    active/pending quests -> solvable quest_catalog quests -> safe quest hubs/clerks/questmaster
        if self.quests is not None:
            eligible_q = self.quests.get_next_eligible_quest(player_state)
            if eligible_q is not None:
                return {
                    "task_type": "quest",
                    "category": "quest",
                    "action": "mastery_quest",
                    "target": str(eligible_q["name"]),
                    "reason": f"Mastery questing: complete quest '{eligible_q['name']}'",
                    "metadata": {
                        "quest_name": eligible_q["name"],
                        "target_mob": eligible_q.get("target_mob"),
                        "target_area": eligible_q.get("target_area"),
                    },
                }
            if hasattr(self.quests, "choose_best_catalog_quest") and hasattr(
                self.quests, "plan_catalog_quest"
            ):
                cat_q = self.quests.choose_best_catalog_quest(player_state)
                if cat_q is not None:
                    planned_q = self.quests.plan_catalog_quest(cat_q, player_state=player_state)
                    if planned_q is not None:
                        return {
                            "task_type": "quest",
                            "category": "quest",
                            "action": "mastery_quest",
                            "target": str(planned_q["name"]),
                            "reason": f"Mastery questing: pursue catalog quest '{planned_q['name']}'",
                            "metadata": {
                                "quest_name": planned_q["name"],
                                "catalog_keyword": cat_q.get("keyword"),
                                "target_mob": planned_q.get("target_mob"),
                                "target_area": planned_q.get("target_area"),
                            },
                        }
            if hasattr(self.quests, "find_nearest_safe_quest_acceptor"):
                acceptor = self.quests.find_nearest_safe_quest_acceptor(
                    player_state,
                    mapper=self.mapper,
                    area_readiness=self.area_readiness,
                )
                if acceptor is not None:
                    if int(acceptor.get("path_len") or 0) == 0:
                        if acceptor.get("mode") == "questmaster":
                            return {
                                "task_type": "quest",
                                "category": "quest",
                                "action": "request_questmaster",
                                "target": str(acceptor["room_key"]),
                                "reason": f"Requesting quest from safe questmaster '{acceptor['mob_name']}'",
                                "metadata": {
                                    "mode": "questmaster",
                                    "room_key": acceptor["room_key"],
                                },
                            }
                        return {
                            "task_type": "quest",
                            "category": "quest",
                            "action": "request_clerk",
                            "target": str(acceptor["room_key"]),
                            "reason": f"Requesting quest from safe quest clerk '{acceptor['mob_name']}'",
                            "metadata": {
                                "mode": "clerk",
                                "room_key": acceptor["room_key"],
                                "phrase": acceptor.get("phrase"),
                            },
                        }
                    return {
                        "task_type": "quest",
                        "category": "quest",
                        "action": "route_quest_hub",
                        "target": str(acceptor["room_key"]),
                        "reason": f"Routing to safe quest {acceptor['mode']} in {acceptor.get('title') or acceptor['room_key']} ({acceptor.get('area') or 'Unknown'})",
                        "metadata": {
                            "mode": acceptor["mode"],
                            "hub": {
                                "room_key": acceptor["room_key"],
                                "title": acceptor.get("title"),
                                "area": acceptor.get("area"),
                            },
                            "path": acceptor.get("path") or [],
                        },
                    }

        # 2. Drain pending identify_queue (non-quest completionist sweep fallback)
        pending_id = self.db.get_pending_identify_queue(limit=1)
        if pending_id and self._is_identify_capable() and not self._is_on_cooldown("mastery:drain_identify"):
            bp_ok = True
            if self.survival is not None and hasattr(self.survival, "can_spend_bp"):
                bp_ok, _ = self.survival.can_spend_bp(2)
            if bp_ok:
                return {
                    "task_type": "equipment",
                    "category": "equipment",
                    "action": "mastery_drain_identify",
                    "target": str(pending_id[0]["item_name"]),
                    "reason": f"Mastery sweep: drain identify_queue ({pending_id[0]['item_name']})",
                    "metadata": {"item": pending_id[0]},
                }

        # 3. Consider & look <mob> inspect uninspected mobs in visited rooms
        uninsp = self.find_uninspected_mob_target(player_state)
        if uninsp is not None:
            return {
                "task_type": "mastery",
                "category": "mastery",
                "action": "mastery_inspect_mob",
                "target": str(uninsp["mob_name"]),
                "reason": (
                    f"Mastery sweep: inspect '{uninsp['mob_name']}' "
                    f"(consider={uninsp['needs_consider']}, look_eq={uninsp['needs_equipment']})"
                ),
                "metadata": uninsp,
            }

        # 4. Visit uncatalogued shops (`list`)
        shop_t = self.find_uncatalogued_shop_target(player_state)
        if shop_t is not None:
            return {
                "task_type": "mastery",
                "category": "mastery",
                "action": "mastery_catalogue_shop",
                "target": str(shop_t["shopkeeper"]),
                "reason": f"Mastery sweep: catalogue shop '{shop_t['shopkeeper']}' ({shop_t.get('area') or 'Unknown'})",
                "metadata": shop_t,
            }

        # 5. Visit unmapped safe frontiers via AreaReadinessManager.pick_next_area_frontier()
        if self.area_readiness is not None and player_state.get("room_key"):
            frontier = self.area_readiness.pick_next_area_frontier(player_state.get("room_key"))
            if frontier is not None:
                return {
                    "task_type": "mastery",
                    "category": "mastery",
                    "action": "mastery_frontier",
                    "target": str(frontier["room_key"]),
                    "reason": (
                        f"Mastery sweep: explore safe frontier {frontier['direction']} "
                        f"in '{frontier['area']}'"
                    ),
                    "metadata": {
                        "frontier": {
                            "room_key": frontier["room_key"],
                            "area": frontier["area"],
                            "direction": frontier["direction"],
                            "title": frontier.get("title"),
                            "path": frontier.get("path", []),
                            "path_len": frontier.get("path_len", 0),
                        }
                    },
                }

        # 6. Farm 3 kills on safe non-guard / non-shopkeeper mobs missing drop data
        farm_t = self.find_safe_drop_farm_target(player_state)
        if farm_t is not None:
            return {
                "task_type": "mastery",
                "category": "mastery",
                "action": "mastery_farm_mob_drops",
                "target": str(farm_t["mob_name"]),
                "reason": (
                    f"Mastery sweep: farm '{farm_t['mob_name']}' for drop table "
                    f"({farm_t['kills_done']}/{self.mob_kill_target} kills)"
                ),
                "metadata": farm_t,
            }

        return None

    # ------------------------------------------------------------------
    # 3. Safe Execution Helpers (CommandGate-only via existing managers)
    # ------------------------------------------------------------------
    async def _travel_path(self, path: list[tuple[str, str]]) -> bool:
        if not path:
            return True
        if self.mapper is None:
            return False
        for direction, next_key in path:
            ok_m, _ = await self.mapper.step_move(direction, expected_to_key=next_key)
            if not ok_m:
                return False
        return True

    async def execute_mastery_task(
        self,
        action: str,
        metadata: dict[str, Any],
        *,
        target: Optional[str] = None,
    ) -> dict[str, Any]:
        """Execute a completionist mastery task through existing CommandGate-backed subsystems."""
        if action == "mastery_drain_identify":
            if self.equipment is not None and hasattr(self.equipment, "drain_identify_queue"):
                res = await self.equipment.drain_identify_queue(max_items=5)
                if not res.get("drained") and self.gate is not None:
                    self.gate._apply_failure_cooldown("mastery:drain_identify", self._clock())
                self.record_snapshot()
                return {"action": action, **res}
            return {"action": action, "drained": 0, "reason": "no_equipment_manager"}

        if action == "mastery_inspect_mob":
            path = metadata.get("path") or []
            if not await self._travel_path(path):
                return {"action": action, "ok": False, "reason": "travel_failed"}
            if self.catalogue is None:
                return {"action": action, "ok": False, "reason": "no_catalogue_manager"}
            kw = str(metadata.get("keyword") or CombatEngine._keyword_from_mob(str(target or "")))
            mob_name = str(metadata.get("mob_name") or target or kw)
            rk = str(metadata.get("room_key") or self.db.get_character_state().get("room_key") or "")
            consider_out = None
            equip_out: list[dict[str, Any]] = []
            if metadata.get("needs_consider", True):
                consider_out = await self.catalogue.inspect_mob_consider(kw, mob_name)
            if metadata.get("needs_equipment", True) and hasattr(self.catalogue, "inspect_mob_equipment"):
                equip_out = await self.catalogue.inspect_mob_equipment(kw, mob_name, room_key=rk)
            if consider_out is None and not equip_out and self.gate is not None:
                self.gate._apply_failure_cooldown(
                    f"mastery:inspect:{rk}:{mob_name.lower()}", self._clock()
                )
            self.record_snapshot()
            return {
                "action": action,
                "ok": True,
                "mob_name": mob_name,
                "consider": consider_out is not None,
                "equipment_items": len(equip_out),
            }

        if action == "mastery_catalogue_shop":
            path = metadata.get("path") or []
            if not await self._travel_path(path):
                return {"action": action, "ok": False, "reason": "travel_failed"}
            if self.catalogue is None:
                return {"action": action, "ok": False, "reason": "no_catalogue_manager"}
            shopkeeper = str(metadata.get("shopkeeper") or target or "")
            rk = str(metadata.get("room_key") or self.db.get_character_state().get("room_key") or "")
            res = await self.catalogue.catalogue_shop(shopkeeper, room_key=rk)
            self.record_snapshot()
            return {"action": action, "ok": bool(res.get("shop_key")), **res}

        if action == "mastery_frontier":
            fr = metadata.get("frontier") or {}
            path = fr.get("path") or []
            if not await self._travel_path(path):
                return {"action": action, "ok": False, "reason": "travel_failed"}
            if self.mapper is None:
                return {"action": action, "ok": False, "reason": "no_mapper"}
            direction = fr.get("direction")
            moved = False
            if direction:
                moved, _ = await self.mapper.step_move(str(direction))
            if not moved:
                steps = await self.mapper.explore(max_steps=1)
                moved = steps > 0
            self.record_snapshot()
            return {
                "action": action,
                "ok": moved,
                "area": fr.get("area"),
                "direction": direction,
            }

        if action == "mastery_farm_mob_drops":
            path = metadata.get("path") or []
            if not await self._travel_path(path):
                return {"action": action, "ok": False, "reason": "travel_failed"}
            if self.combat is None:
                return {"action": action, "ok": False, "reason": "no_combat_engine"}
            mob_name = str(metadata.get("mob_name") or target or "")
            area = metadata.get("area")
            if self.area_readiness is not None:
                res_chk = self.area_readiness.evaluate_resources_to_continue_leveling(
                    area_name=area, target_mob=mob_name
                )
                if not res_chk.get("continue", True):
                    return {"action": action, "ok": False, "reason": res_chk.get("recommended_action", "rest")}
            kw = str(metadata.get("keyword") or CombatEngine._keyword_from_mob(mob_name))
            rot = self.skills.build_combat_rotation() if self.skills is not None else []
            actions = getattr(rot, "combat_actions", rot)
            w_type = (
                self.equipment.get_equipped_weapon_type()
                if (self.equipment is not None and hasattr(self.equipment, "get_equipped_weapon_type"))
                else None
            )
            try:
                c_res = await self.combat.run_combat_step(kw, actions, equipped_weapon_type=w_type)
            except TypeError:
                c_res = await self.combat.run_combat_step(kw, actions)
            rk = str(metadata.get("room_key") or self.db.get_character_state().get("room_key") or "")
            if c_res.get("outcome") in ("fled", "recalled_instead_of_flee", "death", "error"):
                if self.gate is not None:
                    self.gate._apply_failure_cooldown(
                        f"mastery:farm:{rk}:{mob_name.lower()}", self._clock()
                    )
            self.record_snapshot()
            return {"action": action, "ok": True, "mob_name": mob_name, "combat": c_res}

        if action == "mastery_quest" and self.quests is not None:
            qname = str(metadata.get("quest_name") or target or "")
            q_res = await self.quests.run_quest_step(
                target_quest=qname or None,
                mapper=self.mapper,
                combat=self.combat,
                skills=self.skills,
                bosses=self.bosses,
            )
            self.record_snapshot()
            return {"action": action, "ok": bool(q_res.get("executed")), "quest": q_res}

        if action == "request_clerk" and self.quests is not None:
            rk = str(metadata.get("room_key") or target or "")
            q_res = await self.quests.request_clerk_quest(room_key=rk or None, mapper=self.mapper)
            self.record_snapshot()
            return {"action": action, "ok": bool(q_res.get("accepted")), "quest": q_res}

        if action == "request_questmaster" and self.quests is not None:
            rk = str(metadata.get("room_key") or target or "")
            q_res = await self.quests.request_questmaster_quest(room_key=rk or None)
            self.record_snapshot()
            return {"action": action, "ok": bool(q_res.get("accepted")), "quest": q_res}

        if action == "route_quest_hub" and self.quests is not None:
            path = metadata.get("path") or []
            if not await self._travel_path(path):
                return {"action": action, "ok": False, "reason": "hub_travel_incomplete"}
            rk = str(target or metadata.get("room_key") or "")
            if metadata.get("mode") == "questmaster":
                q_res = await self.quests.request_questmaster_quest(room_key=rk or None)
            else:
                q_res = await self.quests.request_clerk_quest(room_key=rk or None, mapper=self.mapper)
            self.record_snapshot()
            return {"action": action, "ok": bool(q_res.get("accepted")), "quest": q_res}

        return {"action": action, "ok": False, "reason": "unsupported_mastery_action"}
