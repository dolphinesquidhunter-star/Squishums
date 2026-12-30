"""Offline builder utilities for Cartobot repository archive storage and FTS5 index population.

This module is strictly an OFFLINE build/tooling layer (`scripts/build_master_db.py` and
tests). Runtime bot modules never call `import_cartobot_repository_archive` or
`rebuild_search_index` at startup; runtime queries go strictly through
`dod_bot_pkg.knowledge_access.KnowledgeRepository`.
"""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from pathlib import Path
from typing import Any, Optional

from dod_bot_pkg.cartobot_web import (
    import_cartobot_web_snapshot,
    parse_cartobot_dot_map,
    parse_cartobot_exits_text,
)
from dod_bot_pkg.db import BotDatabase
from dod_bot_pkg.knowledge_access import (
    classify_seller_category,
    get_historical_dashboard_snapshot,
    get_repository_knowledge_status,
    get_repository_mob_prior,
    get_repository_records,
    get_repository_room_telemetry,
    list_repository_map_assets,
)

IMPORTER_VERSION = "cartobot_repository_archive_v2"
ARCHIVE_REL_DIR = Path("knowledge/cartobot/site-capture/2026-12-28")
LEDGER_KEY = "cartobot_repository_archive_ledger"

REQUIRED_ARCHIVE_FILES = (
    "README.md",
    "INITIAL_CAPTURE.md",
    "dashboard-statistics.json",
    "maps/ALL_AREA_MAPS.dot",
    "maps/screenshots/manifest.json",
)
JSONL_FILES = (
    "data/areas.jsonl",
    "data/vnums.jsonl",
    "data/mobs.jsonl",
    "data/items.jsonl",
    "data/death-rooms.jsonl",
    "data/unexplored-exit-rooms.jsonl",
)


def resolve_repository_root(root_dir: Optional[str | Path] = None) -> Path:
    if root_dir is not None:
        return Path(root_dir)
    return Path(__file__).resolve().parent.parent


def _sha256(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    for raw_line in path.read_text(encoding="utf-8-sig").splitlines():
        line = raw_line.strip()
        if line:
            records.append(json.loads(line))
    return records


def _read_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8-sig"))


def _int_or_none(value: Any) -> Optional[int]:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


def _area_range(text: Any) -> tuple[Optional[int], Optional[int]]:
    nums = [int(n) for n in re.findall(r"\d+", str(text or ""))]
    if len(nums) >= 2:
        return nums[0], nums[1]
    if len(nums) == 1:
        return nums[0], nums[0]
    return None, None


def _item_location(where: Any) -> tuple[Optional[int], Optional[str], Optional[str]]:
    raw = str(where or "").strip()
    if not raw:
        return None, None, None
    m = re.match(r"^#(\d+)\s+([^,]+?)(?:,\s*(.+))?$", raw)
    if not m:
        return None, raw, None
    return int(m.group(1)), m.group(2).strip(), (m.group(3) or "").strip() or None


def _ensure_repository_tables(db: BotDatabase) -> None:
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


def import_cartobot_repository_archive(
    db: BotDatabase,
    *,
    root_dir: Optional[str | Path] = None,
) -> dict[str, Any]:
    """Offline tool: ingest the repository Cartobot archive into persistent SQLite tables."""
    root = resolve_repository_root(root_dir)
    archive = root / ARCHIVE_REL_DIR
    if not archive.is_dir():
        ledger = db.get_kv(LEDGER_KEY)
        if isinstance(ledger, dict) and ledger.get("snapshot_id"):
            return {"status": "cached", "imported": False, **ledger}
        return {"status": "unavailable", "imported": False, "reason": "archive_directory_missing"}

    _ensure_repository_tables(db)
    missing = [rel for rel in REQUIRED_ARCHIVE_FILES + JSONL_FILES if not (archive / rel).is_file()]
    dot_paths = sorted((archive / "maps").glob("*.dot"))
    svg_paths = sorted((archive / "maps" / "visual").glob("*.svg")) if (archive / "maps" / "visual").is_dir() else []
    screenshot_paths = sorted((archive / "maps" / "screenshots").rglob("*.png")) if (archive / "maps" / "screenshots").is_dir() else []
    manifest = _read_json(archive / "maps/screenshots/manifest.json") if (archive / "maps/screenshots/manifest.json").is_file() else {}
    manifest_assets: dict[str, dict[str, Any]] = {}
    for item in manifest.get("screenshots") or []:
        rel = item.get("file")
        if rel:
            manifest_assets[f"{ARCHIVE_REL_DIR.as_posix()}/maps/screenshots/{rel}"] = item

    all_source_paths = sorted(
        {archive / rel for rel in REQUIRED_ARCHIVE_FILES + JSONL_FILES}
        | set(dot_paths)
        | set(svg_paths)
        | set(screenshot_paths)
    )
    if missing:
        raise FileNotFoundError("Cartobot archive incomplete; missing: " + ", ".join(missing[:12]))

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

    datasets = {rel: _read_jsonl(archive / rel) for rel in JSONL_FILES}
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
                exits.append({"from_vnum": vnum, **edge, "exit_provenance": "observed"})

    for path in dot_paths:
        if path.stem.upper() == "ALL_AREA_MAPS":
            continue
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
                exits.append({**edge, "exit_provenance": "observed"})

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
        how_text = row.get("how")
        mob_src: Optional[str] = None
        if isinstance(how_text, str) and how_text.lower().startswith("dropped by "):
            mob_src = how_text[len("dropped by "):].strip() or None
        seller_cat = classify_seller_category(how_text, seller_name=mob_src)
        items.append({
            "item_key": f"repo-item:{index}:{_sha256(name.encode('utf-8'))[:12]}",
            "item_name": name,
            "how_obtained": how_text,
            "seller_category": seller_cat,
            "mob_source": mob_src,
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
    imported = import_cartobot_web_snapshot(
        db,
        snapshot_payload,
        base_url=str(dashboard.get("source_url") or "repository://cartobot"),
        snapshot_id=snapshot_id,
        content_sha256=archive_hash,
        source_state_ts=str(dashboard.get("captured_at") or ""),
    )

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
        existing_item = db.conn.execute(
            "SELECT item_key FROM items WHERE LOWER(name)=LOWER(?) LIMIT 1",
            (item_name,),
        ).fetchone()
        if existing_item:
            continue
        # The current operational items schema intentionally has no seller_category
        # column. Preserve that source-only classification verbatim in the historical
        # evidence text and full cartobot_repository_records payload instead of passing
        # an unsupported keyword or mutating the operational schema.
        seller_hint = str(item.get("seller_category") or "").strip()
        if seller_hint:
            evidence_text = (evidence_text + "; " if evidence_text else "") + (
                "historical seller/acquisition category: " + seller_hint
            )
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
                (
                    meta["path"],
                    meta["sha256"],
                    meta["byte_size"],
                    meta["unit_count"],
                    meta["unit_kind"],
                    IMPORTER_VERSION,
                    snapshot_id,
                ),
            )

        raw_datasets = {
            "areas": ("data/areas.jsonl", areas_raw, lambda r, i: str(r.get("area") or i)),
            "rooms": ("data/vnums.jsonl", rooms_raw, lambda r, i: str(r.get("vnum") or i)),
            "mobs": ("data/mobs.jsonl", mobs_raw, lambda r, i: f"{i}:{_sha256(json.dumps(r, sort_keys=True).encode())[:12]}"),
            "items": ("data/items.jsonl", items_raw, lambda r, i: f"{i}:{_sha256(json.dumps(r, sort_keys=True).encode())[:12]}"),
            "death_rooms": ("data/death-rooms.jsonl", death_raw, lambda r, i: str(r.get("vnum") or i)),
            "unexplored_exit_rooms": ("data/unexplored-exit-rooms.jsonl", frontier_raw, lambda r, i: str(r.get("vnum") or i)),
            "dashboard": ("dashboard-statistics.json", [dashboard], lambda r, i: "dashboard"),
        }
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
                    (
                        dataset,
                        key_fn(row, index),
                        source_path,
                        row.get("source_url"),
                        json.dumps(row, ensure_ascii=False, sort_keys=True),
                        snapshot_id,
                    ),
                )

        for path in dot_paths + svg_paths + screenshot_paths:
            rel = path.relative_to(root).as_posix()
            raw = source_bytes[rel]
            suffix = path.suffix.lower()
            asset_type = (
                "screenshot"
                if suffix in (".png", ".jpg", ".jpeg", ".webp")
                else ("map_svg" if suffix == ".svg" else "map_dot")
            )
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
                (
                    rel,
                    asset_type,
                    area_slug,
                    meta.get("source_url"),
                    meta.get("panel"),
                    meta.get("heading"),
                    _sha256(raw),
                    len(raw),
                    raw,
                    snapshot_id,
                ),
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


DEFAULT_QUERY_TEMPLATES: dict[str, tuple[str, str]] = {
    "area_by_name": (
        "Lookup area metadata and recommended levels by name",
        "SELECT area, slug, vnum_min, vnum_max, room_count, unexplored_exits, danger_rooms "
        "FROM cartobot_areas WHERE LOWER(area) LIKE LOWER(:pattern) ORDER BY area LIMIT 25",
    ),
    "rooms_by_area": (
        "List Cartobot rooms and flags for an area ordered by VNUM",
        "SELECT vnum, name, area, flags, visits, raw_exits "
        "FROM cartobot_rooms WHERE LOWER(area) = LOWER(:area) ORDER BY vnum ASC LIMIT 500",
    ),
    "items_by_seller_category": (
        "List archived item leads filtered by distinct seller_category",
        "SELECT item_name, how_obtained, seller_category, mob_source, area_name, room_vnum, price_text, identified_text "
        "FROM cartobot_items WHERE seller_category = :seller_category ORDER BY item_name ASC LIMIT 200",
    ),
    "class_skills_by_level": (
        "List class skills/spells ordered by unlock level",
        "SELECT class, type, level, name, adept_pct, min_pos, required_style "
        "FROM skills WHERE LOWER(class) = LOWER(:class_name) AND level <= :max_level ORDER BY level ASC, name ASC",
    ),
    "mob_prior_by_keyword": (
        "Lookup historical Cartobot mob encounter statistics",
        "SELECT mob_line, keyword, kill_level, wins, flees, deaths, notes "
        "FROM cartobot_mobs WHERE LOWER(COALESCE(keyword, '')) = LOWER(:keyword) ORDER BY wins DESC LIMIT 20",
    ),
}


def rebuild_search_index(db: BotDatabase) -> dict[str, int]:
    """Offline builder: populate squishums_search_documents, squishums_search_fts, and query templates."""
    db._ensure_search_fts()
    docs: list[tuple[Any, ...]] = []

    def _add(
        doc_key: str,
        domain: str,
        source_table: str,
        source_record_id: str,
        title: str,
        body: str,
        *,
        provenance: str,
        confidence: float,
        verification_status: str,
        applicable_class: Optional[str] = None,
        applicable_race: Optional[str] = None,
        min_level: Optional[int] = None,
        max_level: Optional[int] = None,
        captured_at: Optional[str] = None,
        metadata: Optional[dict[str, Any]] = None,
    ) -> None:
        docs.append(
            (
                doc_key,
                domain,
                source_table,
                source_record_id,
                title[:240],
                body[:4000],
                provenance,
                float(confidence),
                verification_status,
                applicable_class,
                applicable_race,
                min_level,
                max_level,
                captured_at,
                json.dumps(metadata or {}, ensure_ascii=False, sort_keys=True),
            )
        )

    for r in db.conn.execute("SELECT * FROM help_topics").fetchall():
        kw = str(r["primary_keyword"] or "")
        _add(
            f"help:{kw}",
            "help",
            "help_topics",
            kw,
            f"Help: {kw}",
            f"{r['keywords_raw'] or kw}\n{r['body_plain'] or ''}",
            provenance="documented_help",
            confidence=0.85,
            verification_status="documented",
            min_level=_int_or_none(r["min_level"]),
            captured_at=r["captured_at"],
            metadata={"aliases": r["aliases_json"]},
        )

    for r in db.conn.execute("SELECT * FROM skills").fetchall():
        cls = str(r["class"] or "")
        nm = str(r["name"] or "")
        lvl = int(r["level"] or 1)
        _add(
            f"skill:{cls.lower()}:{r['type']}:{nm.lower()}",
            "class_skills",
            "skills",
            f"{cls}:{nm}",
            f"{cls} {r['type']} {nm} (Lv {lvl})",
            f"Class={cls}; Type={r['type']}; Name={nm}; Level={lvl}; Adept={r['adept_pct']}%; "
            f"MinPos={r['min_pos'] or 'unknown'}; Style={r['required_style'] or 'any'}",
            provenance="slist_capture",
            confidence=0.95,
            verification_status="documented",
            applicable_class=cls,
            min_level=lvl,
            captured_at=r["updated_at"],
            metadata={"min_pos": r["min_pos"], "required_style": r["required_style"], "adept_pct": r["adept_pct"]},
        )

    for r in db.conn.execute("SELECT * FROM areas").fetchall():
        aname = str(r["name"] or "")
        _add(
            f"area:{aname.lower()}",
            "world_topology",
            "areas",
            aname,
            f"Area: {aname}",
            f"Area={aname}; Author={r['author'] or ''}; LevelRange={r['level_range'] or ''}; "
            f"AvgMob={r['avg_mob_level']}; Rec={r['rec_min_level']}-{r['rec_max_level']}",
            provenance="areas_index",
            confidence=0.80,
            verification_status="documented",
            min_level=_int_or_none(r["rec_min_level"]),
            max_level=_int_or_none(r["rec_max_level"]),
            captured_at=r["captured_at"],
        )

    for r in db.conn.execute("SELECT * FROM cartobot_areas").fetchall():
        aname = str(r["area"] or "")
        _add(
            f"cb_area:{aname.lower()}",
            "world_topology",
            "cartobot_areas",
            aname,
            f"Cartobot Area: {aname}",
            f"Area={aname}; VNUM={r['vnum_min']}-{r['vnum_max']}; Rooms={r['room_count']}; "
            f"DangerRooms={r['danger_rooms']}; UnexploredExits={r['unexplored_exits']}",
            provenance="cartobot_historical_archive",
            confidence=0.45,
            verification_status="unverified",
            captured_at=r["updated_at"],
            metadata={"vnum_min": r["vnum_min"], "vnum_max": r["vnum_max"]},
        )

    for r in db.conn.execute("SELECT * FROM cartobot_rooms").fetchall():
        vnum = int(r["vnum"])
        _add(
            f"cb_room:{vnum}",
            "map_knowledge",
            "cartobot_rooms",
            str(vnum),
            f"#{vnum} {r['name']} ({r['area']})",
            f"VNUM=#{vnum}; Title={r['name']}; Area={r['area']}; Flags={r['flags']}; "
            f"Visits={r['visits']}; Exits={r['raw_exits']}",
            provenance="cartobot_historical_archive",
            confidence=0.45,
            verification_status="unverified",
            captured_at=r["reconciled_at_utc"],
            metadata={"vnum": vnum, "area": r["area"], "flags": r["flags"]},
        )

    for r in db.conn.execute("SELECT * FROM cartobot_mobs").fetchall():
        mk = str(r["mob_key"])
        kl = _int_or_none(r["kill_level"])
        _add(
            f"cb_mob:{mk}",
            "historical_mobs",
            "cartobot_mobs",
            mk,
            f"{r['mob_line']} ({r['keyword'] or ''})",
            f"Mob={r['mob_line']}; Keyword={r['keyword'] or ''}; KillLv~{kl}; "
            f"Wins={r['wins']}; Flees={r['flees']}; Deaths={r['deaths']}; Notes={r['notes']}",
            provenance="cartobot_historical_archive",
            confidence=0.42,
            verification_status="unverified",
            min_level=kl,
            captured_at=r["updated_at"],
            metadata={"wins": r["wins"], "flees": r["flees"], "deaths": r["deaths"]},
        )

    for r in db.conn.execute("SELECT * FROM cartobot_items").fetchall():
        ik = str(r["item_key"])
        item_columns = set(r.keys())
        # Older operational schemas store the original how_obtained/mob_source
        # fields but not the derived seller_category column. Recompute the same
        # conservative label from those retained source facts; do not require a
        # destructive migration or drop the original source payload.
        seller_category = (
            r["seller_category"] if "seller_category" in item_columns
            else classify_seller_category(
                r["how_obtained"], seller_name=r["mob_source"]
            )
        )
        _add(
            f"cb_item:{ik}",
            "items",
            "cartobot_items",
            ik,
            f"{r['item_name']} [{seller_category}]",
            f"Item={r['item_name']}; SellerCategory={seller_category}; How={r['how_obtained'] or ''}; "
            f"Area={r['area_name'] or ''}; Room=#{r['room_vnum'] or '?'} {r['room_title'] or ''}; "
            f"Price={r['price_text'] or ''}; Identified={r['identified_text'] or ''}",
            provenance="cartobot_historical_archive",
            confidence=0.42,
            verification_status="unverified",
            captured_at=r["updated_at"],
            metadata={"seller_category": seller_category, "room_vnum": r["room_vnum"]},
        )

    for r in db.conn.execute("SELECT * FROM quests").fetchall():
        qn = str(r["name"] or "")
        _add(
            f"quest:{qn.lower()}",
            "quests",
            "quests",
            qn,
            f"Quest: {qn}",
            f"Quest={qn}; Area={r['target_area'] or ''}; TargetMob={r['target_mob'] or ''}; "
            f"TargetItem={r['target_item'] or ''}; Reward={r['rewards_text'] or ''}; "
            f"{r['raw_assignment_text'] or ''}",
            provenance=str(r["source_type"] or "quest_catalog"),
            confidence=0.70,
            verification_status=str(r["status"] or "discovered"),
            min_level=_int_or_none(r["min_level"]),
            captured_at=r["updated_at"] or r["captured_at"],
        )

    for r in db.conn.execute("SELECT * FROM quest_catalog").fetchall():
        qt = str(r["title"] or r["keyword"] or "")
        _add(
            f"qcat:{r['id']}:{qt.lower()}",
            "quests",
            "quest_catalog",
            str(r["id"]),
            f"Quest Catalog: {qt}",
            f"Title={qt}; Keyword={r['keyword'] or ''}; Type={r['entry_type'] or ''}; "
            f"Level={r['suggested_level'] or ''}; Difficulty={r['difficulty'] or ''}; "
            f"Mobiles={r['mobiles_rating'] or ''}; Overall={r['overall_rating'] or ''}; "
            f"{r['story_text'] or ''}",
            provenance="documented_help",
            confidence=0.75,
            verification_status="documented",
            min_level=_int_or_none(r["suggested_level"]),
            captured_at=r["updated_at"] or r["created_at"],
        )

    for r in db.conn.execute("SELECT * FROM knowledge_claims WHERE active = 1").fetchall():
        ck = str(r["claim_key"] or r["id"])
        src_type = str(r["source_type"] or "")
        _add(
            f"claim:{ck}",
            "combat_evidence" if "combat" in str(r["domain"] or "") else "world_claims",
            "knowledge_claims",
            str(r["id"]),
            f"[{r['domain']}] {r['subject']} ({r['predicate']})",
            str(r["claim_summary"] or r["source_text"] or ""),
            provenance=src_type or "knowledge_claim",
            confidence=float(r["confidence"] or 0.5),
            verification_status=str(r["verification_status"] or "unverified"),
            applicable_class=r["applicable_class"],
            applicable_race=r["applicable_race"],
            min_level=_int_or_none(r["applicable_min_level"]),
            max_level=_int_or_none(r["applicable_max_level"]),
            captured_at=r["updated_at_iso"] or r["captured_at_iso"],
        )

    for r in db.conn.execute("SELECT * FROM world_knowledge_entries").fetchall():
        wk = f"{r['entry_key']}:{r['provenance']}"
        _add(
            f"world:{wk.lower()}",
            "world_claims",
            "world_knowledge_entries",
            str(r["id"]),
            f"{r['category']}: {r['name']}",
            f"{r['summary'] or ''} {r['structured_json'] or ''}",
            provenance=str(r["provenance"] or "documented"),
            confidence=float(r["confidence"] or 0.5),
            verification_status="verified" if float(r["confidence"] or 0.0) >= 0.8 else "advisory",
            captured_at=r["updated_at"],
        )

    db.conn.execute("BEGIN")
    try:
        db.conn.execute("DELETE FROM squishums_search_documents")
        db.conn.executemany(
            """
            INSERT INTO squishums_search_documents (
                doc_key, domain, source_table, source_record_id, title, body,
                provenance, confidence, verification_status, applicable_class,
                applicable_race, min_level, max_level, captured_at, metadata_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            docs,
        )
        try:
            db.conn.execute("INSERT INTO squishums_search_fts(squishums_search_fts) VALUES('rebuild')")
        except sqlite3.Error:
            pass
        for qkey, (desc, sql_txt) in DEFAULT_QUERY_TEMPLATES.items():
            db.conn.execute(
                """
                INSERT INTO squishums_query_templates (query_key, description, sql_text, updated_at)
                VALUES (?, ?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(query_key) DO UPDATE SET
                    description=excluded.description,
                    sql_text=excluded.sql_text,
                    updated_at=CURRENT_TIMESTAMP
                """,
                (qkey, desc, sql_txt),
            )
        db.conn.commit()
    except Exception:
        db.conn.rollback()
        raise

    return {
        "search_documents": len(docs),
        "query_templates": len(DEFAULT_QUERY_TEMPLATES),
    }


__all__ = [
    "ARCHIVE_REL_DIR",
    "DEFAULT_QUERY_TEMPLATES",
    "IMPORTER_VERSION",
    "LEDGER_KEY",
    "get_historical_dashboard_snapshot",
    "get_repository_knowledge_status",
    "get_repository_mob_prior",
    "get_repository_records",
    "get_repository_room_telemetry",
    "import_cartobot_repository_archive",
    "list_repository_map_assets",
    "rebuild_search_index",
    "resolve_repository_root",
]
