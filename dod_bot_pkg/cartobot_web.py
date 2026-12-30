"""Read-only-source Cartobot reconciliation helpers; no web fetching or data import exists here."""
from __future__ import annotations
import re
from typing import Any, Optional
from dod_bot_pkg.db import BotDatabase

_TOWN_BLACKMOOR_RE = re.compile(r"\\btown\\s+of\\s+blackmoor\\b", re.IGNORECASE)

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
    """Reconcile imported Cartobot records against local empirical rooms & exits.

    Never overwrites local `rooms` or `room_exits`, and never marks Cartobot data verified.
    """
    local_rooms = _safe_room_list_from_db(db)
    local_by_vnum: dict[int, list[dict[str, Any]]] = {}
    for lr in local_rooms:
        if lr.get("vnum") is not None:
            local_by_vnum.setdefault(int(lr["vnum"]), []).append(lr)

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
    for er in exit_rows:
        fv = er["from_vnum"]
        if fv is None:
            continue
        d_low = str(er["direction"] or "").strip().lower()
        tv = er["to_vnum"] if er["to_vnum"] is not None else er["dest_vnum"]
        local_exits_by_vnum.setdefault(int(fv), {})[d_low] = {
            "from_room_key": er["from_room_key"],
            "to_room_key": er["to_room_key"],
            "to_vnum": int(tv) if tv is not None else None,
            "verified": int(er["verified"] or 0),
        }

    cb_rooms = db.list_cartobot_rooms()
    cb_exits = db.list_cartobot_exits()
    counts = {
        "matching_rooms": 0,
        "missing_local_rooms": 0,
        "title_mismatches": 0,
        "area_mismatches": 0,
        "matching_exits": 0,
        "missing_local_exits": 0,
        "exit_conflicts": 0,
        "incomplete_exits": 0,
    }

    for cr in cb_rooms:
        vnum = int(cr["vnum"])
        c_title = str(cr.get("name") or "").strip()
        c_area = str(cr.get("area") or "").strip()
        matches = local_by_vnum.get(vnum, [])
        if not matches:
            counts["missing_local_rooms"] += 1
            db.conn.execute(
                "UPDATE cartobot_rooms SET reconciled_status = 'cartobot_only' WHERE vnum = ? AND reconciled_status != 'verified_live'",
                (vnum,),
            )
            db.upsert_cartobot_discrepancy(
                discrepancy_id=f"missing_local_room:{vnum}",
                category="missing_local_room",
                vnum=vnum,
                room_key=None,
                direction=None,
                local_value=None,
                cartobot_value=f"{c_title} ({c_area})",
                resolution_status="open",
                commit=False,
            )
            continue

        # Prefer clean, visited, empirical local record over any phantom title artifact
        from dod_bot_pkg.mapper import _is_non_room_interleaved_line

        clean_matches = [
            m for m in matches
            if str(m.get("title") or "").strip() not in ("", "Unknown Room")
            and not _is_non_room_interleaved_line(str(m.get("title") or ""))
        ]
        pool = clean_matches if clean_matches else matches
        best_local = sorted(
            pool,
            key=lambda m: (1 if int(m.get("visited") or 0) == 1 else 0, 1 if m.get("provenance") == "live_observation" else 0),
            reverse=True,
        )[0]
        rk = str(best_local["room_key"])
        l_title = str(best_local.get("title") or "").strip()
        l_area = str(best_local.get("area") or "").strip()

        room_has_conflict = False
        if _norm_title_area(l_title) != _norm_title_area(c_title):
            room_has_conflict = True
            counts["title_mismatches"] += 1
            db.upsert_cartobot_discrepancy(
                discrepancy_id=f"title_mismatch:{vnum}",
                category="title_mismatch",
                vnum=vnum,
                room_key=rk,
                local_value=l_title,
                cartobot_value=c_title,
                resolution_status="open",
                commit=False,
            )
        if _norm_title_area(l_area) != _norm_title_area(c_area):
            room_has_conflict = True
            counts["area_mismatches"] += 1
            db.upsert_cartobot_discrepancy(
                discrepancy_id=f"area_mismatch:{vnum}",
                category="area_mismatch",
                vnum=vnum,
                room_key=rk,
                local_value=l_area,
                cartobot_value=c_area,
                resolution_status="open",
                commit=False,
            )
        if not room_has_conflict:
            counts["matching_rooms"] += 1
            if int(best_local.get("visited") or 0) == 1:
                db.conn.execute(
                    "UPDATE cartobot_rooms SET reconciled_status = 'matched_local' WHERE vnum = ? AND reconciled_status != 'verified_live'",
                    (vnum,),
                )

    for ce in cb_exits:
        fv = int(ce["from_vnum"])
        d_low = str(ce["direction"] or "").strip().lower()
        c_tv = int(ce["to_vnum"]) if ce.get("to_vnum") is not None else None
        is_inc = bool(int(ce.get("is_incomplete") or 0) == 1)
        is_locked = bool(int(ce.get("is_locked") or 0) == 1)

        if is_inc or is_locked:
            counts["incomplete_exits"] += 1
            db.upsert_cartobot_discrepancy(
                discrepancy_id=f"incomplete_exit:{fv}:{d_low}",
                category="incomplete_exit",
                vnum=fv,
                direction=d_low,
                local_value=None,
                cartobot_value=str(ce.get("raw_token") or "?"),
                resolution_status="open",
                commit=False,
            )

        local_edge = local_exits_by_vnum.get(fv, {}).get(d_low)
        if local_edge is None:
            if c_tv is not None:
                counts["missing_local_exits"] += 1
                db.upsert_cartobot_discrepancy(
                    discrepancy_id=f"missing_local_exit:{fv}:{d_low}",
                    category="missing_local_exit",
                    vnum=fv,
                    direction=d_low,
                    local_value=None,
                    cartobot_value=f"#{c_tv}",
                    resolution_status="open",
                    commit=False,
                )
            continue

        l_tv = local_edge.get("to_vnum")
        if c_tv is not None and l_tv is not None and int(c_tv) != int(l_tv):
            counts["exit_conflicts"] += 1
            db.conn.execute(
                "UPDATE cartobot_exits SET conflict_status = 'conflict' WHERE from_vnum = ? AND direction = ? AND local_verified = 0",
                (fv, d_low),
            )
            db.upsert_cartobot_discrepancy(
                discrepancy_id=f"exit_conflict:{fv}:{d_low}",
                category="exit_conflict",
                vnum=fv,
                room_key=local_edge.get("from_room_key"),
                direction=d_low,
                local_value=f"#{l_tv}",
                cartobot_value=f"#{c_tv}",
                resolution_status="open",
                commit=False,
            )
        elif c_tv is not None and l_tv is not None and int(c_tv) == int(l_tv):
            counts["matching_exits"] += 1
            new_status = "verified_match" if int(local_edge.get("verified") or 0) == 1 else "matched_local"
            db.conn.execute(
                "UPDATE cartobot_exits SET conflict_status = ? WHERE from_vnum = ? AND direction = ? AND local_verified = 0",
                (new_status, fv, d_low),
            )

    if not inside_savepoint:
        db.conn.commit()
    db.invalidate_edges_cache()
    return counts

