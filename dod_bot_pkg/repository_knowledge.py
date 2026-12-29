"""Load the checked-in Cartobot world archive into the BotBrain's durable SQLite store.

This importer is local-only: it never contacts the Cartobot website, never sends game
commands, and never upgrades Cartobot observations to live-verified facts. Raw source
records and map binaries are retained alongside normalized query tables.
"""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any, Optional

from dod_bot_pkg.cartobot_web import (
    import_cartobot_web_snapshot,
    parse_cartobot_dot_map,
    parse_cartobot_exits_text,
)
from dod_bot_pkg.db import BotDatabase

IMPORTER_VERSION = "cartobot_repository_archive_v1"
ARCHIVE_RELATIVE_PATH = Path("knowledge/cartobot/site-capture/2026-12-28")
LEDGER_KEY = "cartobot_repository_archive_ledger"

JSONL_FILES = (
    "data/areas.jsonl",
    "data/vnums.jsonl",
    "data/mobs.jsonl",
    "data/items.jsonl",
    "data/death-rooms.jsonl",
    "data/unexplored-exit-rooms.jsonl",
)
JSON_FILES = (
    "dashboard-statistics.json",
    "maps/screenshots/manifest.json",
)


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for line_no, raw in enumerate(path.read_text(encoding="utf-8-sig").splitlines(), 1):
        if not raw.strip():
            continue
        try:
            value = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ValueError(f"{path}:{line_no}: invalid JSONL record: {exc}") from exc
        if not isinstance(value, dict):
            raise ValueError(f"{path}:{line_no}: expected JSON object")
        rows.append(value)
    return rows


def _read_json(path: Path) -> dict[str, Any]:
    value = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(value, dict):
        raise ValueError(f"{path}: expected JSON object")
    return value


def _int_or_none(value: Any) -> Optional[int]:
    if value is None or isinstance(value, bool):
        return None
    match = re.search(r"-?\d+", str(value))
    return int(match.group(0)) if match else None


def _area_range(value: Any) -> tuple[Optional[int], Optional[int]]:
    nums = re.findall(r"\d+", str(value or "").replace(",", ""))
    if len(nums) < 2:
        return None, None
    return int(nums[0]), int(nums[1])


def _item_location(where: Any) -> tuple[Optional[int], Optional[str], Optional[str]]:
    raw = str(where or "").strip()
    match = re.search(r"#(\d+)\s+([^,]+?)(?:,\s*(.+))?$", raw)
    if not match:
        return None, None, None
    return int(match.group(1)), match.group(2).strip() or None, match.group(3).strip() or None


def _ensure_archive_tables(db: BotDatabase) -> None:
    db.conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS cartobot_repository_sources (
            source_path TEXT PRIMARY KEY,
            source_sha256 TEXT NOT NULL,
            byte_size INTEGER NOT NULL,
            unit_count INTEGER NOT NULL,
            unit_kind TEXT NOT NULL,
            importer_version TEXT NOT NULL,
            snapshot_id TEXT NOT NULL,
            imported_at_utc TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS cartobot_repository_records (
            dataset TEXT NOT NULL,
            record_key TEXT NOT NULL,
            source_path TEXT NOT NULL,
            source_url TEXT,
            record_json TEXT NOT NULL,
            snapshot_id TEXT NOT NULL,
            PRIMARY KEY(dataset, record_key)
        );
        CREATE INDEX IF NOT EXISTS idx_cartobot_repo_records_source
            ON cartobot_repository_records(source_path);
        CREATE TABLE IF NOT EXISTS cartobot_repository_map_assets (
            asset_path TEXT PRIMARY KEY,
            asset_type TEXT NOT NULL,
            area_slug TEXT,
            source_url TEXT,
            panel INTEGER,
            heading TEXT,
            content_sha256 TEXT NOT NULL,
            byte_size INTEGER NOT NULL,
            content BLOB NOT NULL,
            snapshot_id TEXT NOT NULL,
            imported_at_utc TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE INDEX IF NOT EXISTS idx_cartobot_repo_map_area
            ON cartobot_repository_map_assets(area_slug, asset_type);
        """
    )
    db.conn.commit()


def import_cartobot_repository_archive(
    db: BotDatabase,
    *,
    root_dir: Optional[str | Path] = None,
) -> dict[str, Any]:
    """Idempotently import local Cartobot datasets, telemetry, topology and map binaries.

    Existing live room/exit data is reconciled by the established Cartobot importer and
    is not overwritten. Cartobot kill levels and death markers remain advisory evidence.
    """
    root = Path(root_dir) if root_dir is not None else Path(__file__).resolve().parent.parent
    archive = root / ARCHIVE_RELATIVE_PATH
    if not archive.is_dir():
        cached_ledger = db.get_kv(LEDGER_KEY)
        if isinstance(cached_ledger, dict):
            return {
                "status": "cached",
                "imported": False,
                **cached_ledger,
                "reason": "repository_archive_not_present_but_local_database_is_populated",
            }
        return {"status": "unavailable", "reason": "cartobot_archive_directory_missing", "imported": False}

    _ensure_archive_tables(db)
    source_paths = [archive / p for p in (*JSONL_FILES, *JSON_FILES)]
    map_root = archive / "maps"
    dot_paths = sorted(p for p in map_root.rglob("*.dot") if p.is_file())
    svg_paths = sorted(p for p in (map_root / "visual").glob("*.svg") if p.is_file())
    manifest = _read_json(archive / "maps/screenshots/manifest.json")
    manifest_assets: dict[str, dict[str, Any]] = {}
    for area in manifest.get("areas") or []:
        slug = str(area.get("area_slug") or "").strip()
        for shot in area.get("screenshots") or []:
            rel = str(shot.get("file") or "").strip()
            if rel:
                manifest_assets[rel] = {
                    "area_slug": slug,
                    "source_url": area.get("source_url"),
                    "panel": shot.get("panel"),
                    "heading": shot.get("heading"),
                }
    screenshot_paths = [root / rel for rel in sorted(manifest_assets)]
    all_source_paths = source_paths + dot_paths + svg_paths + screenshot_paths
    missing = [str(p.relative_to(root)) for p in all_source_paths if not p.is_file()]
    if missing:
        raise FileNotFoundError("Cartobot archive is incomplete; missing: " + ", ".join(missing[:12]))

    source_meta: list[dict[str, Any]] = []
    source_bytes: dict[str, bytes] = {}
    for path in all_source_paths:
        rel = path.relative_to(root).as_posix()
        raw = path.read_bytes()
        source_bytes[rel] = raw
        if path.suffix.lower() == ".jsonl":
            unit_count = len([line for line in raw.splitlines() if line.strip()])
            unit_kind = "jsonl_record"
        elif path.suffix.lower() in (".json",):
            unit_count, unit_kind = 1, "json_document"
        elif path.suffix.lower() in (".png", ".jpg", ".jpeg", ".webp"):
            unit_count, unit_kind = 1, "image_asset"
        else:
            unit_count, unit_kind = len(raw.splitlines()), "text_line"
        source_meta.append({
            "path": rel,
            "sha256": _sha256(raw),
            "byte_size": len(raw),
            "unit_count": unit_count,
            "unit_kind": unit_kind,
        })
    digest_payload = json.dumps(
        [(m["path"], m["sha256"]) for m in source_meta],
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    archive_hash = _sha256(digest_payload)
    snapshot_id = f"cartobot-repository:{archive_hash[:20]}"
    previous = db.get_kv(LEDGER_KEY)
    if (
        isinstance(previous, dict)
        and previous.get("importer_version") == IMPORTER_VERSION
        and previous.get("archive_sha256") == archive_hash
    ):
        return {
            "status": "unchanged",
            "imported": False,
            "snapshot_id": snapshot_id,
            "archive_sha256": archive_hash,
            "source_files": len(source_meta),
            "source_units": sum(m["unit_count"] for m in source_meta),
            "map_assets": len(dot_paths) + len(svg_paths) + len(screenshot_paths),
            "reason": "archive_hash_matches_database_ledger",
        }

    datasets = {
        rel: _read_jsonl(archive / rel)
        for rel in JSONL_FILES
    }
    dashboard = _read_json(archive / "dashboard-statistics.json")
    areas_raw = datasets["data/areas.jsonl"]
    rooms_raw = datasets["data/vnums.jsonl"]
    mobs_raw = datasets["data/mobs.jsonl"]
    items_raw = datasets["data/items.jsonl"]
    death_raw = datasets["data/death-rooms.jsonl"]
    frontier_raw = datasets["data/unexplored-exit-rooms.jsonl"]

    areas: list[dict[str, Any]] = []
    for row in areas_raw:
        lo, hi = _area_range(row.get("vnum_range"))
        areas.append({
            "area": str(row.get("area") or ""),
            "slug": re.sub(r"[^a-z0-9]+", "_", str(row.get("area") or "").lower()).strip("_"),
            "vnum_min": lo,
            "vnum_max": hi,
            "room_count": _int_or_none(row.get("rooms")) or 0,
            "unexplored_exits": _int_or_none(row.get("unexplored_exits")) or 0,
            "danger_rooms": _int_or_none(row.get("danger_rooms")) or 0,
            "html_url": row.get("source_url"),
        })

    rooms: list[dict[str, Any]] = []
    exits: list[dict[str, Any]] = []
    seen_exits: set[tuple[int, str]] = set()
    for row in rooms_raw:
        vnum = _int_or_none(row.get("vnum"))
        if vnum is None or vnum <= 0:
            continue
        area = str(row.get("area") or "Unknown")
        raw_exits = str(row.get("exits") or "")
        rooms.append({
            "vnum": vnum,
            "name": str(row.get("name") or f"Room #{vnum}"),
            "area": area,
            "area_slug": re.sub(r"[^a-z0-9]+", "_", area.lower()).strip("_"),
            "flags": str(row.get("flags") or ""),
            "visits": max(0, _int_or_none(row.get("visits")) or 0),
            "raw_exits": raw_exits,
        })
        for edge in parse_cartobot_exits_text(raw_exits):
            key = (vnum, str(edge["direction"]))
            if key not in seen_exits:
                seen_exits.add(key)
                exits.append({"from_vnum": vnum, **edge})

    # DOT exports contribute topology omitted from the rendered vnums table. They never
    # replace the source room table's titles, flags, visit counts, or other observations.
    for path in dot_paths:
        if path.stem.upper() == "ALL_AREA_MAPS":
            continue  # retain the aggregate graph as an asset; don't mislabel it as one area
        rel = path.relative_to(root).as_posix()
        area_slug = path.stem
        parsed = parse_cartobot_dot_map(
            source_bytes[rel].decode("utf-8", errors="replace"),
            default_area=area_slug.replace("-", " ").title(),
        )
        known_vnums = {int(r["vnum"]) for r in rooms}
        for room in parsed["rooms"]:
            if int(room["vnum"]) not in known_vnums:
                rooms.append(room)
                known_vnums.add(int(room["vnum"]))
        for edge in parsed["exits"]:
            key = (int(edge["from_vnum"]), str(edge["direction"]))
            if key not in seen_exits:
                seen_exits.add(key)
                exits.append(edge)

    mobs: list[dict[str, Any]] = []
    for index, row in enumerate(mobs_raw):
        line = str(row.get("mob") or "").strip()
        if not line:
            continue
        mobs.append({
            "mob_key": f"repo-mob:{index}:{_sha256(line.encode('utf-8'))[:12]}",
            "mob_line": line,
            "keyword": row.get("keyword"),
            "kill_level": _int_or_none(row.get("kill_level")),
            "wins": max(0, _int_or_none(row.get("wins")) or 0),
            "flees": max(0, _int_or_none(row.get("flees")) or 0),
            "deaths": max(0, _int_or_none(row.get("deaths")) or 0),
            "notes": str(row.get("special") or ""),
            "guessed_areas": [],
        })

    items: list[dict[str, Any]] = []
    for index, row in enumerate(items_raw):
        name = str(row.get("item") or "").strip()
        if not name:
            continue
        room_vnum, room_title, area_name = _item_location(row.get("where"))
        items.append({
            "item_key": f"repo-item:{index}:{_sha256(name.encode('utf-8'))[:12]}",
            "item_name": name,
            "how_obtained": row.get("how"),
            "area_name": area_name,
            "room_vnum": room_vnum,
            "room_title": room_title,
            "price_text": str(row.get("price_or_count")) if row.get("price_or_count") is not None else None,
            "identified_text": row.get("identified"),
            "structured_stats": {},
        })

    passages = []
    for row in dashboard.get("known_passages") or []:
        passages.append({
            "destination": row.get("destination"),
            "price_text": row.get("price"),
            "npc_name": row.get("paid_to"),
            "from_vnum": row.get("from_room"),
            "taken_flag": str(row.get("taken") or "").strip().lower() in ("yes", "true", "1"),
        })
    snapshot_payload = {
        "areas": areas,
        "rooms": rooms,
        "exits": exits,
        "mobs": mobs,
        "items": items,
        "passages": passages,
    }
    # The established importer has its own SAVEPOINT, preserves local empirical rooms,
    # and marks the Cartobot layer as unverified. Raw archive rows are retained below.
    imported = import_cartobot_web_snapshot(
        db,
        snapshot_payload,
        base_url=str(dashboard.get("source_url") or "repository://cartobot"),
        snapshot_id=snapshot_id,
        content_sha256=archive_hash,
        source_state_ts=str(dashboard.get("captured_at") or ""),
    )

    # Publish Cartobot-discovered items into the established item catalogue as
    # review-only leads. EquipmentManager already refuses needs_review items, so
    # discovery improves retrieval without making unidentified gear equip-eligible.
    for item in items:
        item_name = str(item.get("item_name") or "").strip()
        if not item_name:
            continue
        location = " ".join(
            part for part in (
                f"room #{item.get('room_vnum')}" if item.get("room_vnum") is not None else "",
                str(item.get("room_title") or ""),
                str(item.get("area_name") or ""),
            ) if part
        )
        evidence_text = "; ".join(
            part for part in (
                str(item.get("how_obtained") or ""),
                location,
                str(item.get("price_text") or ""),
                str(item.get("identified_text") or ""),
            ) if part
        )
        # Never downgrade an existing locally identified item merely because the
        # archive has a weaker description of the same name.
        existing_item = db.conn.execute(
            "SELECT item_key FROM items WHERE LOWER(name)=LOWER(?) LIMIT 1",
            (item_name,),
        ).fetchone()
        if existing_item:
            continue
        db.upsert_item(
            name=item_name,
            keywords=item_name,
            item_type="cartobot_unverified",
            raw_identify_text=evidence_text or "Historical Cartobot item/source observation.",
            source="cartobot_repository_archive",
            origin_mob=item.get("mob_source"),
            needs_review=True,
            review_reason=(
                "Historical Cartobot discovery only; current availability, identity, "
                "class/race restrictions, stats and equip legality require verification."
            ),
        )

    db.conn.execute("BEGIN")
    try:
        for meta in source_meta:
            db.conn.execute(
                """
                INSERT INTO cartobot_repository_sources
                    (source_path, source_sha256, byte_size, unit_count, unit_kind,
                     importer_version, snapshot_id, imported_at_utc)
                VALUES (?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(source_path) DO UPDATE SET
                    source_sha256=excluded.source_sha256,
                    byte_size=excluded.byte_size,
                    unit_count=excluded.unit_count,
                    unit_kind=excluded.unit_kind,
                    importer_version=excluded.importer_version,
                    snapshot_id=excluded.snapshot_id,
                    imported_at_utc=CURRENT_TIMESTAMP
                """,
                (meta["path"], meta["sha256"], meta["byte_size"], meta["unit_count"],
                 meta["unit_kind"], IMPORTER_VERSION, snapshot_id),
            )

        raw_datasets = {
            "areas": ("data/areas.jsonl", areas_raw, lambda r, i: str(r.get("area") or i)),
            "rooms": ("data/vnums.jsonl", rooms_raw, lambda r, i: str(r.get("vnum") or i)),
            "mobs": ("data/mobs.jsonl", mobs_raw, lambda r, i: f"{i}:{_sha256(json.dumps(r, sort_keys=True).encode())[:12]}"),
            "items": ("data/items.jsonl", items_raw, lambda r, i: f"{i}:{_sha256(json.dumps(r, sort_keys=True).encode())[:12]}"),
            "death_rooms": ("data/death-rooms.jsonl", death_raw, lambda r, i: str(r.get("vnum") or i)),
            "unexplored_exit_rooms": ("data/unexplored-exit-rooms.jsonl", frontier_raw, lambda r, i: str(r.get("vnum") or i)),
        }
        raw_datasets["dashboard"] = ("dashboard-statistics.json", [dashboard], lambda r, i: "dashboard")
        for dataset, (source_path, rows, key_fn) in raw_datasets.items():
            for index, row in enumerate(rows):
                db.conn.execute(
                    """
                    INSERT INTO cartobot_repository_records
                        (dataset, record_key, source_path, source_url, record_json, snapshot_id)
                    VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(dataset, record_key) DO UPDATE SET
                        source_path=excluded.source_path,
                        source_url=excluded.source_url,
                        record_json=excluded.record_json,
                        snapshot_id=excluded.snapshot_id
                    """,
                    (dataset, key_fn(row, index), source_path, row.get("source_url"),
                     json.dumps(row, ensure_ascii=False, sort_keys=True), snapshot_id),
                )

        for path in dot_paths + svg_paths + screenshot_paths:
            rel = path.relative_to(root).as_posix()
            raw = source_bytes[rel]
            suffix = path.suffix.lower()
            asset_type = "screenshot" if suffix in (".png", ".jpg", ".jpeg", ".webp") else ("map_svg" if suffix == ".svg" else "map_dot")
            meta = manifest_assets.get(rel, {})
            area_slug = meta.get("area_slug") or (path.stem if suffix in (".svg", ".dot") else None)
            db.conn.execute(
                """
                INSERT INTO cartobot_repository_map_assets
                    (asset_path, asset_type, area_slug, source_url, panel, heading,
                     content_sha256, byte_size, content, snapshot_id, imported_at_utc)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(asset_path) DO UPDATE SET
                    asset_type=excluded.asset_type,
                    area_slug=excluded.area_slug,
                    source_url=excluded.source_url,
                    panel=excluded.panel,
                    heading=excluded.heading,
                    content_sha256=excluded.content_sha256,
                    byte_size=excluded.byte_size,
                    content=excluded.content,
                    snapshot_id=excluded.snapshot_id,
                    imported_at_utc=CURRENT_TIMESTAMP
                """,
                (rel, asset_type, area_slug, meta.get("source_url"), meta.get("panel"),
                 meta.get("heading"), _sha256(raw), len(raw), raw, snapshot_id),
            )

        db.conn.execute(
            """
            INSERT INTO bot_kv (key, value_json, updated_at)
            VALUES ('cartobot_repository_dashboard', ?, CURRENT_TIMESTAMP)
            ON CONFLICT(key) DO UPDATE SET
                value_json=excluded.value_json, updated_at=CURRENT_TIMESTAMP
            """,
            (json.dumps(dashboard, ensure_ascii=False, sort_keys=True),),
        )
        db.conn.commit()
    except Exception:
        db.conn.rollback()
        raise

    ledger = {
        "importer_version": IMPORTER_VERSION,
        "archive_sha256": archive_hash,
        "snapshot_id": snapshot_id,
        "source_files": len(source_meta),
        "source_units": sum(m["unit_count"] for m in source_meta),
        "map_assets": len(dot_paths) + len(svg_paths) + len(screenshot_paths),
        "records": {
            "areas": len(areas_raw),
            "rooms": len(rooms_raw),
            "mobs": len(mobs_raw),
            "items": len(items_raw),
            "death_rooms": len(death_raw),
            "unexplored_exit_rooms": len(frontier_raw),
        },
    }
    db.set_kv(LEDGER_KEY, ledger)
    return {"status": "imported", "imported": True, **ledger, "snapshot": imported.get("snapshot_id")}


def get_repository_knowledge_status(db: BotDatabase) -> dict[str, Any]:
    """Return local archive import coverage and durable map-asset availability."""
    ledger = db.get_kv(LEDGER_KEY)
    if not isinstance(ledger, dict):
        return {"status": "not_imported", "source_files": 0, "source_units": 0, "map_assets": 0}
    assets = db.conn.execute(
        "SELECT asset_type, COUNT(*) AS n, COALESCE(SUM(byte_size), 0) AS bytes "
        "FROM cartobot_repository_map_assets GROUP BY asset_type"
    ).fetchall()
    return {
        "status": "ready",
        **ledger,
        "map_assets_by_type": {str(row["asset_type"]): int(row["n"]) for row in assets},
        "map_asset_bytes": sum(int(row["bytes"] or 0) for row in assets),
    }


def get_repository_records(
    db: BotDatabase,
    dataset: str,
    *,
    record_key: Optional[str] = None,
    limit: int = 5000,
) -> list[dict[str, Any]]:
    """Retrieve original repository evidence records without losing source field semantics."""
    exists = db.conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='cartobot_repository_records'"
    ).fetchone()
    if not exists:
        return []
    sql = "SELECT dataset, record_key, source_path, source_url, record_json, snapshot_id FROM cartobot_repository_records WHERE dataset=?"
    args: list[Any] = [str(dataset)]
    if record_key is not None:
        sql += " AND record_key=?"
        args.append(str(record_key))
    sql += " ORDER BY record_key LIMIT ?"
    args.append(max(1, min(int(limit), 20000)))
    result = []
    for row in db.conn.execute(sql, args).fetchall():
        try:
            payload = json.loads(row["record_json"])
        except (TypeError, ValueError):
            payload = {}
        result.append({
            "dataset": row["dataset"],
            "record_key": row["record_key"],
            "source_path": row["source_path"],
            "source_url": row["source_url"],
            "snapshot_id": row["snapshot_id"],
            "record": payload,
        })
    return result


def list_repository_map_assets(
    db: BotDatabase,
    *,
    area_slug: Optional[str] = None,
    asset_type: Optional[str] = None,
    include_content: bool = False,
    limit: int = 1000,
) -> list[dict[str, Any]]:
    """List offline map assets; optionally return their exact stored bytes."""
    exists = db.conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='cartobot_repository_map_assets'"
    ).fetchone()
    if not exists:
        return []
    sql = (
        "SELECT asset_path, asset_type, area_slug, source_url, panel, heading, "
        "content_sha256, byte_size, snapshot_id"
        + (", content" if include_content else "")
        + " FROM cartobot_repository_map_assets WHERE 1=1"
    )
    args: list[Any] = []
    if area_slug:
        sql += " AND area_slug=?"
        args.append(area_slug)
    if asset_type:
        sql += " AND asset_type=?"
        args.append(asset_type)
    sql += " ORDER BY asset_path LIMIT ?"
    args.append(max(1, min(int(limit), 5000)))
    return [
        {**dict(row), **({"content": bytes(row["content"])} if include_content else {})}
        for row in db.conn.execute(sql, args).fetchall()
    ]


def get_historical_dashboard_snapshot(db: BotDatabase) -> Optional[dict[str, Any]]:
    """Return the dated Cartobot dashboard snapshot; callers must not treat it as live state."""
    payload = db.get_kv("cartobot_repository_dashboard")
    if not isinstance(payload, dict):
        return None
    return payload


def get_repository_room_telemetry(
    db: BotDatabase,
    *,
    vnums: Optional[set[int]] = None,
) -> dict[int, dict[str, Any]]:
    """Return dated Cartobot room observations keyed by vnum, without promoting them to live facts.

    Death-room markers, source flags, visit counts and unexplored-exit markers remain
    separate fields so callers can apply cautious scoring without rewriting local rooms.
    """
    exists = db.conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='cartobot_repository_records'"
    ).fetchone()
    if not exists:
        return {}
    wanted = {int(v) for v in vnums} if vnums is not None else None
    rows = db.conn.execute(
        "SELECT dataset, record_json FROM cartobot_repository_records "
        "WHERE dataset IN ('rooms', 'death_rooms', 'unexplored_exit_rooms')"
    ).fetchall()
    result: dict[int, dict[str, Any]] = {}
    for row in rows:
        try:
            payload = json.loads(row["record_json"] or "{}")
        except (TypeError, ValueError):
            continue
        vnum = _int_or_none(payload.get("vnum"))
        if vnum is None or (wanted is not None and vnum not in wanted):
            continue
        entry = result.setdefault(vnum, {
            "vnum": vnum,
            "archive_death_room": False,
            "archive_unexplored_exit_room": False,
            "archive_visit_count": None,
            "archive_source_flags": "",
            "provenance": "cartobot_repository_snapshot",
            "snapshot_date": "2026-12-28",
        })
        dataset = str(row["dataset"])
        if dataset == "death_rooms":
            entry["archive_death_room"] = True
        elif dataset == "unexplored_exit_rooms":
            entry["archive_unexplored_exit_room"] = True
        elif dataset == "rooms":
            visits = _int_or_none(payload.get("visits"))
            entry["archive_visit_count"] = max(0, visits or 0)
            entry["archive_source_flags"] = str(payload.get("flags") or "")
    return result


def get_repository_mob_prior(db: BotDatabase, mob_name: str) -> Optional[dict[str, Any]]:
    """Return an unambiguous exact-name or exact-keyword historical mob prior."""
    raw = re.sub(r"^\s*(?:a|an|the)\s+", "", str(mob_name or ""), flags=re.IGNORECASE).strip()
    wanted = re.sub(r"[^a-z0-9]+", " ", raw.lower()).strip()
    if not wanted:
        return None
    exists = db.conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='cartobot_mobs'"
    ).fetchone()
    if not exists:
        return None
    rows = db.conn.execute(
        "SELECT mob_line, keyword, kill_level, wins, flees, deaths, notes, snapshot_id "
        "FROM cartobot_mobs"
    ).fetchall()
    exact_line_matches: list[dict[str, Any]] = []
    keyword_matches: list[dict[str, Any]] = []
    for row in rows:
        keyword = re.sub(r"[^a-z0-9]+", " ", str(row["keyword"] or "").lower()).strip()
        line = str(row["mob_line"] or "")
        line_name = re.sub(r"^\s*(?:a|an|the)\s+", "", line, flags=re.IGNORECASE)
        line_name = re.sub(r"\s+(?:is|are)\s+here\.?\s*$", "", line_name, flags=re.IGNORECASE)
        normalized_line = re.sub(r"[^a-z0-9]+", " ", line_name.lower()).strip()
        record = dict(row)
        if normalized_line == wanted:
            exact_line_matches.append(record)
        elif keyword and keyword == wanted:
            keyword_matches.append(record)
    # Prefer one exact full-line match. A shared keyword (e.g. "guard") is not
    # enough to identify a species or variant, so ambiguous keyword matches fail closed.
    matches = exact_line_matches if len(exact_line_matches) == 1 else (
        keyword_matches if not exact_line_matches and len(keyword_matches) == 1 else []
    )
    if len(matches) != 1:
        return None
    return {
        **matches[0],
        "provenance": "cartobot_historical_archive",
        "is_live_verified": False,
    }
