"""Read-only-source Cartobot reconciliation helpers; no web fetching or data import exists here."""
from __future__ import annotations
import re
from typing import Any, Optional
from dod_bot_pkg.db import BotDatabase
from dod_bot_pkg.parser import strip_ansi

_TOWN_BLACKMOOR_RE = re.compile(r"\btown\s+of\s+blackmoor\b", re.IGNORECASE)

def is_town_of_blackmoor(area_name: Optional[str]) -> bool:
    """True if `area_name` refers to Town of Blackmoor (guarded against town danger-flag conflation)."""
    a = str(area_name or "").strip()
    if not a:
        return False
    return bool(_TOWN_BLACKMOOR_RE.search(a) or a.lower() == "blackmoor")


def sanitize_cartobot_room_flags(area_name: Optional[str], raw_flags: str) -> str:
    """Keep raw metadata transparent while guarding Town of Blackmoor against false combat-danger tags."""
    flags = str(raw_flags or "").strip()
    if not flags:
        return ""
    if is_town_of_blackmoor(area_name):
        # Preserve non-combat/healer/safe metadata and rewrite bare 'danger' to non-lethal advisory token
        tokens = [t.strip() for t in re.split(r"[,;/|\s]+", flags) if t.strip()]
        cleaned: list[str] = []
        for t in tokens:
            if t.lower() in ("danger", "dangerous"):
                cleaned.append("town_caution_ignored")
            else:
                cleaned.append(t)
        return ",".join(dict.fromkeys(cleaned))
    return flags


def _norm_title_area(val: Optional[str]) -> str:
    return re.sub(r"\s+", " ", strip_ansi(str(val or "")).strip().lower())


def _safe_room_list_from_db(db: BotDatabase) -> list[dict[str, Any]]:
    rows = db.conn.execute(
        "SELECT room_key, vnum, title, area, visited, provenance, verification_status FROM rooms"
    ).fetchall()
    return [dict(r) for r in rows]


def reconcile_cartobot_with_local(
    db: BotDatabase,
    *,
    world_intel: Optional[Any] = None,
    inside_savepoint: bool = False,
) -> dict[str, Any]:
    """Compare historical Cartobot rows with local observations without writing either dataset."""
    local_rooms = _safe_room_list_from_db(db)
    local_by_vnum: dict[int, list[dict[str, Any]]] = {}
    for room in local_rooms:
        if room.get("vnum") is not None:
            local_by_vnum.setdefault(int(room["vnum"]), []).append(room)

    local_exits_by_vnum: dict[int, dict[str, dict[str, Any]]] = {}
    exit_rows = db.conn.execute(
        """
        SELECT re.from_room_key, re.direction, re.to_room_key, re.to_vnum, re.verified,
               r_from.vnum AS from_vnum, r_to.vnum AS dest_vnum
        FROM room_exits re
        JOIN rooms r_from ON r_from.room_key = re.from_room_key
        LEFT JOIN rooms r_to ON r_to.room_key = re.to_room_key
        """
    ).fetchall()
    for row in exit_rows:
        if row["from_vnum"] is None:
            continue
        direction = str(row["direction"] or "").strip().lower()
        destination = row["to_vnum"] if row["to_vnum"] is not None else row["dest_vnum"]
        local_exits_by_vnum.setdefault(int(row["from_vnum"]), {})[direction] = {
            "to_vnum": int(destination) if destination is not None else None,
            "verified": int(row["verified"] or 0),
        }

    counts = {
        "matching_rooms": 0, "missing_local_rooms": 0, "title_mismatches": 0,
        "area_mismatches": 0, "matching_exits": 0, "missing_local_exits": 0,
        "exit_conflicts": 0, "incomplete_exits": 0,
    }
    for cartobot_room in db.list_cartobot_rooms():
        vnum = int(cartobot_room["vnum"])
        matches = local_by_vnum.get(vnum, [])
        if not matches:
            counts["missing_local_rooms"] += 1
            continue
        from dod_bot_pkg.mapper import _is_non_room_interleaved_line
        clean = [
            item for item in matches
            if str(item.get("title") or "").strip() not in ("", "Unknown Room")
            and not _is_non_room_interleaved_line(str(item.get("title") or ""))
        ]
        pool = clean or matches
        best = sorted(
            pool,
            key=lambda item: (
                1 if int(item.get("visited") or 0) == 1 else 0,
                1 if item.get("provenance") == "live_observation" else 0,
            ),
            reverse=True,
        )[0]
        if _norm_title_area(best.get("title")) != _norm_title_area(cartobot_room.get("name")):
            counts["title_mismatches"] += 1
        if _norm_title_area(best.get("area")) != _norm_title_area(cartobot_room.get("area")):
            counts["area_mismatches"] += 1
        if (
            _norm_title_area(best.get("title")) == _norm_title_area(cartobot_room.get("name"))
            and _norm_title_area(best.get("area")) == _norm_title_area(cartobot_room.get("area"))
        ):
            counts["matching_rooms"] += 1

    for cartobot_exit in db.list_cartobot_exits():
        from_vnum = int(cartobot_exit["from_vnum"])
        direction = str(cartobot_exit["direction"] or "").strip().lower()
        target_vnum = int(cartobot_exit["to_vnum"]) if cartobot_exit.get("to_vnum") is not None else None
        incomplete = int(cartobot_exit.get("is_incomplete") or 0) == 1
        locked = int(cartobot_exit.get("is_locked") or 0) == 1
        if incomplete or locked:
            counts["incomplete_exits"] += 1
        local_edge = local_exits_by_vnum.get(from_vnum, {}).get(direction)
        if local_edge is None:
            if target_vnum is not None:
                counts["missing_local_exits"] += 1
            continue
        local_target = local_edge.get("to_vnum")
        if target_vnum is not None and local_target is not None:
            if target_vnum == int(local_target):
                counts["matching_exits"] += 1
            else:
                counts["exit_conflicts"] += 1
    return counts
