#!/usr/bin/env python3
"""One-time, replayable Cartobot source/bundle/map ingestion into a fresh SQLite DB.

This intentionally constructs a NEW destination DB. It never opens or modifies the
user's original dod_master.db. Source claims remain Cartobot-documented/player data,
never locally verified empirical facts.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sqlite3
import sys
from pathlib import Path
from typing import Any, Optional

# Executing a file under scripts/ sets sys.path[0] to that directory; explicitly
# add the repository root so the existing package imports resolve in CLI/CI runs.
REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from dod_bot_pkg.cartobot_importer import import_cartobot_bundle
from dod_bot_pkg.cartobot_web import import_cartobot_web_snapshot, parse_cartobot_exits_text
from dod_bot_pkg.db import BotDatabase
from dod_bot_pkg.knowledge_assets import (
    create_database_backup,
    import_map_assets,
    restore_database_backup,
)
from dod_bot_pkg.parser import is_non_mob_entity


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def slugify(value: str) -> str:
    text = str(value or "").strip().lower()
    text = text.replace("&", " and ")
    text = re.sub(r"[^a-z0-9]+", "-", text)
    return text.strip("-")


def read_jsonl(path: Path) -> tuple[list[dict[str, Any]], dict[str, Any], list[dict[str, Any]]]:
    raw = path.read_bytes()
    records: list[dict[str, Any]] = []
    rejects: list[dict[str, Any]] = []
    for line_no, raw_line in enumerate(raw.splitlines(), 1):
        if not raw_line.strip():
            continue
        try:
            row = json.loads(raw_line)
            if not isinstance(row, dict):
                raise ValueError("JSONL value is not an object")
            row["_source_line"] = line_no
            row["_source_line_sha256"] = sha256_bytes(raw_line)
            records.append(row)
        except Exception as exc:
            rejects.append({
                "source_path": path.as_posix(),
                "source_line": line_no,
                "reason": f"{type(exc).__name__}: {exc}",
                "raw_line_sha256": sha256_bytes(raw_line),
            })
    return records, {
        "source_path": path.as_posix(),
        "sha256": sha256_bytes(raw),
        "byte_size": len(raw),
        "physical_lines": len(raw.splitlines()),
        "parsed_records": len(records),
        "rejected_records": len(rejects),
    }, rejects


def vnum_range(value: Any) -> tuple[Optional[int], Optional[int]]:
    numbers = re.findall(r"\d+", str(value or ""))
    if len(numbers) >= 2:
        return int(numbers[0]), int(numbers[1])
    if len(numbers) == 1:
        return int(numbers[0]), int(numbers[0])
    return None, None


def unique_by_key(
    records: list[dict[str, Any]],
    key_fn,
    source_path: str,
    rejects: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    accepted: dict[str, dict[str, Any]] = {}
    for row in records:
        key = str(key_fn(row) or "").strip()
        if not key:
            rejects.append({
                "source_path": source_path,
                "source_line": row.get("_source_line"),
                "reason": "missing deterministic natural key",
                "raw_line_sha256": row.get("_source_line_sha256"),
            })
            continue
        prior = accepted.get(key)
        if prior is None:
            accepted[key] = row
            continue
        prior_cmp = {k: v for k, v in prior.items() if not k.startswith("_source_")}
        row_cmp = {k: v for k, v in row.items() if not k.startswith("_source_")}
        if prior_cmp == row_cmp:
            rejects.append({
                "source_path": source_path,
                "source_line": row.get("_source_line"),
                "reason": f"exact duplicate source record; retained first occurrence for key {key}",
                "raw_line_sha256": row.get("_source_line_sha256"),
            })
        else:
            rejects.append({
                "source_path": source_path,
                "source_line": row.get("_source_line"),
                "reason": f"conflicting duplicate natural key {key}; retained first occurrence and did not overwrite",
                "raw_line_sha256": row.get("_source_line_sha256"),
            })
    return list(accepted.values())


def build_snapshot(capture_root: Path) -> tuple[dict[str, Any], dict[str, Any], list[dict[str, Any]]]:
    data_dir = capture_root / "data"
    paths = {
        name: data_dir / f"{name}.jsonl"
        for name in (
            "areas", "vnums", "death-rooms", "unexplored-exit-rooms", "mobs", "items"
        )
    }
    source_manifest: dict[str, Any] = {}
    rejects: list[dict[str, Any]] = []
    raw: dict[str, list[dict[str, Any]]] = {}
    for name, path in paths.items():
        if not path.is_file():
            source_manifest[name] = {"source_path": path.as_posix(), "status": "MISSING"}
            raw[name] = []
            continue
        rows, entry, bad = read_jsonl(path)
        source_manifest[name] = entry
        rejects.extend(bad)
        raw[name] = rows

    for name in ("README.md", "INITIAL_CAPTURE.md"):
        doc = capture_root / name
        if doc.is_file():
            raw_doc = doc.read_bytes()
            source_manifest[name] = {
                "source_path": doc.as_posix(),
                "sha256": sha256_bytes(raw_doc),
                "byte_size": len(raw_doc),
                "status": "inventoried_documentation_only",
            }
        else:
            source_manifest[name] = {"source_path": doc.as_posix(), "status": "MISSING"}

    screenshot_manifest_path = capture_root / "maps" / "screenshots" / "manifest.json"
    if screenshot_manifest_path.is_file():
        raw_sm = screenshot_manifest_path.read_bytes()
        source_manifest["maps/screenshots/manifest.json"] = {
            "source_path": screenshot_manifest_path.as_posix(),
            "sha256": sha256_bytes(raw_sm),
            "byte_size": len(raw_sm),
            "status": "parsed_by_asset_importer",
        }
    else:
        source_manifest["maps/screenshots/manifest.json"] = {
            "source_path": screenshot_manifest_path.as_posix(), "status": "MISSING"
        }

    dashboard_path = capture_root / "dashboard-statistics.json"
    dashboard: dict[str, Any] = {}
    if dashboard_path.is_file():
        raw_dash = dashboard_path.read_bytes()
        try:
            dashboard = json.loads(raw_dash)
            source_manifest["dashboard-statistics"] = {
                "source_path": dashboard_path.as_posix(),
                "sha256": sha256_bytes(raw_dash),
                "byte_size": len(raw_dash),
                "status": "parsed",
            }
        except Exception as exc:
            rejects.append({
                "source_path": dashboard_path.as_posix(),
                "reason": f"{type(exc).__name__}: {exc}",
            })
            source_manifest["dashboard-statistics"] = {"status": "REJECTED"}
    else:
        source_manifest["dashboard-statistics"] = {"status": "MISSING"}

    areas_raw = raw["areas"]
    areas: list[dict[str, Any]] = []
    for row in unique_by_key(areas_raw, lambda x: slugify(x.get("area")), paths["areas"].as_posix(), rejects):
        name = str(row.get("area") or "").strip()
        vmin, vmax = vnum_range(row.get("vnum_range"))
        if not name:
            rejects.append({"source_path": paths["areas"].as_posix(), "source_line": row.get("_source_line"), "reason": "area name missing"})
            continue
        areas.append({
            "area": name,
            "slug": slugify(name),
            "vnum_min": vmin,
            "vnum_max": vmax,
            "room_count": int(row.get("rooms") or 0),
            "unexplored_exits": int(row.get("unexplored_exits") or 0),
            "danger_rooms": int(row.get("danger_rooms") or 0),
            "status_text": "",
            "html_url": row.get("source_url"),
        })

    death_vnums = {
        int(x["vnum"]) for x in raw["death-rooms"]
        if x.get("vnum") is not None and str(x.get("vnum")).isdigit()
    }
    unexplored_vnums = {
        int(x["vnum"]) for x in raw["unexplored-exit-rooms"]
        if x.get("vnum") is not None and str(x.get("vnum")).isdigit()
    }

    rooms: list[dict[str, Any]] = []
    exits: list[dict[str, Any]] = []
    room_source_map: list[dict[str, Any]] = []
    vnums_path = paths["vnums"].as_posix()
    accepted_vnums = unique_by_key(raw["vnums"], lambda x: x.get("vnum"), vnums_path, rejects)
    exit_source_map: list[dict[str, Any]] = []
    for row in accepted_vnums:
        try:
            vnum = int(row["vnum"])
        except Exception:
            rejects.append({"source_path": vnums_path, "source_line": row.get("_source_line"), "reason": "invalid vnum"})
            continue
        area_name = str(row.get("area") or "Unknown").strip()
        flags = {x.strip().lower() for x in re.split(r"[,| ]+", str(row.get("flags") or "")) if x.strip()}
        if row.get("death_room") or vnum in death_vnums:
            flags.add("danger")
        if row.get("unexplored_exit_room") or vnum in unexplored_vnums:
            flags.add("unexplored")
        raw_exits = str(row.get("exits") or "")
        rooms.append({
            "vnum": vnum,
            "name": str(row.get("name") or f"Room #{vnum}"),
            "area": area_name,
            "area_slug": slugify(area_name),
            "flags": ",".join(sorted(flags)),
            "visits": max(0, int(row.get("visits") or 0)),
            "raw_exits": raw_exits,
        })
        room_source_map.append({
            "source_path": vnums_path,
            "source_line": row.get("_source_line"),
            "source_line_sha256": row.get("_source_line_sha256"),
            "destination_table": "cartobot_rooms",
            "destination_key": {"vnum": vnum},
        })
        for edge in parse_cartobot_exits_text(raw_exits):
            exits.append({
                "from_vnum": vnum,
                "direction": edge["direction"],
                "to_vnum": edge.get("to_vnum"),
                "is_locked": edge.get("is_locked", False),
                "is_incomplete": edge.get("is_incomplete", False),
                "raw_token": edge.get("raw_token", ""),
            })
            exit_source_map.append({
                "source_path": vnums_path,
                "source_line": row.get("_source_line"),
                "source_line_sha256": row.get("_source_line_sha256"),
                "destination_table": "cartobot_exits",
                "destination_key": {"from_vnum": vnum, "direction": edge["direction"]},
            })

    source_dispositions: list[dict[str, Any]] = []
    mobs_path = paths["mobs"].as_posix()
    mobs: list[dict[str, Any]] = []
    mob_source_map: list[dict[str, Any]] = []
    for row in raw["mobs"]:
        mob_line = str(row.get("mob") or "").strip()
        if not mob_line:
            rejects.append({"source_path": mobs_path, "source_line": row.get("_source_line"), "reason": "mob line missing", "raw_line_sha256": row.get("_source_line_sha256")})
            continue
        if is_non_mob_entity(mob_line):
            source_dispositions.append({
                "source_path": mobs_path,
                "source_line": row.get("_source_line"),
                "source_line_sha256": row.get("_source_line_sha256"),
                "natural_key": mob_line,
                "disposition": "excluded_non_mob_entity",
                "reason": "Existing Cartobot parser classified this source line as a player, AFK entity, fixture, board, corpse or other non-huntable entity.",
                "destination_record": None,
            })
            continue
        signature = "|".join(str(row.get(k) or "") for k in ("mob", "keyword", "kill_level", "wins", "flees", "deaths"))
        mob_key = "cartobot-mob:" + sha256_bytes(signature.encode("utf-8"))[:32]
        mobs.append({
            "mob_key": mob_key,
            "mob_line": mob_line,
            "keyword": row.get("keyword"),
            "kill_level": int(row["kill_level"]) if str(row.get("kill_level") or "").isdigit() else None,
            "wins": max(0, int(row.get("wins") or 0)),
            "flees": max(0, int(row.get("flees") or 0)),
            "deaths": max(0, int(row.get("deaths") or 0)),
            "notes": str(row.get("special") or ""),
            "guessed_areas": [],
        })
        mob_source_map.append({
            "source_path": mobs_path,
            "source_line": row.get("_source_line"),
            "source_line_sha256": row.get("_source_line_sha256"),
            "destination_table": "cartobot_mobs",
            "destination_key": {"mob_key": mob_key},
        })

    items_path = paths["items"].as_posix()
    items: list[dict[str, Any]] = []
    item_source_map: list[dict[str, Any]] = []
    item_natural_keys: dict[str, tuple[dict[str, Any], dict[str, Any]]] = {}
    for row in raw["items"]:
        item_name = str(row.get("item") or "").strip()
        if not item_name:
            rejects.append({"source_path": items_path, "source_line": row.get("_source_line"), "reason": "item name missing", "raw_line_sha256": row.get("_source_line_sha256")})
            continue
        where = str(row.get("where") or "")
        place = re.search(r"#(\d+)\s+([^,]+?),\s*([^#]+)", where)
        room_vnum = int(place.group(1)) if place else None
        room_title = place.group(2).strip() if place else None
        area_name = place.group(3).strip() if place else None
        key_text = item_name.casefold() + "|" + str(room_vnum or "") + "|" + where
        item_key = "cartobot-item:" + sha256_bytes(key_text.encode("utf-8"))[:32]
        price_value = row.get("price_or_count")
        price_text = str(price_value) if price_value is not None else None
        price_copper = int(price_value) if isinstance(price_value, int) else None
        item_record = {
            "item_key": item_key,
            "item_name": item_name,
            "how_obtained": row.get("how"),
            "area_name": area_name,
            "room_vnum": room_vnum,
            "room_title": room_title,
            "price_text": price_text,
            "price_copper": price_copper,
            "identified_text": str(row.get("identified") or ""),
            "structured_stats": {},
        }
        prior = item_natural_keys.get(item_key)
        if prior:
            prior_row, prior_record = prior
            prior_cmp = {k: v for k, v in prior_row.items() if not k.startswith("_source_")}
            row_cmp = {k: v for k, v in row.items() if not k.startswith("_source_")}
            source_dispositions.append({
                "source_path": items_path,
                "source_line": row.get("_source_line"),
                "source_line_sha256": row.get("_source_line_sha256"),
                "natural_key": item_key,
                "disposition": "exact_duplicate_item" if prior_cmp == row_cmp else "conflicting_duplicate_item",
                "reason": (
                    "Identical duplicate source row; first occurrence retained."
                    if prior_cmp == row_cmp
                    else "Different source values share the same item natural key; first occurrence retained to prevent silent overwrite."
                ),
                "retained_source_line": prior_row.get("_source_line"),
                "destination_record": {"item_key": item_key},
            })
            continue
        item_natural_keys[item_key] = (row, item_record)
        items.append(item_record)
        item_source_map.append({
            "source_path": items_path,
            "source_line": row.get("_source_line"),
            "source_line_sha256": row.get("_source_line_sha256"),
            "destination_table": "cartobot_items",
            "destination_key": {"item_key": item_key},
            "location_parse": {"room_vnum": room_vnum, "area_name": area_name, "room_title": room_title},
        })

    passages: list[dict[str, Any]] = []
    for row in dashboard.get("known_passages", []) if isinstance(dashboard, dict) else []:
        destination = str(row.get("destination") or "").strip()
        if not destination:
            rejects.append({"source_path": dashboard_path.as_posix(), "reason": "passage destination missing"})
            continue
        passage_key = "cartobot-passage:" + sha256_bytes(
            json.dumps(row, sort_keys=True).encode("utf-8")
        )[:32]
        passages.append({
            "passage_key": passage_key,
            "destination": destination,
            "price_text": row.get("price"),
            "npc_name": row.get("paid_to"),
            "from_vnum": row.get("from_room"),
            "taken_flag": str(row.get("taken") or "").strip().lower() in {"yes", "true", "1"},
        })

    data: dict[str, Any] = {
        "areas": areas,
        "rooms": rooms,
        "exits": exits,
        "mobs": mobs,
        "items": items,
        "passages": passages,
    }
    accepted_area_keys = {str(x.get("area") or "").casefold(): x for x in areas}
    area_source_map = [
        {
            "source_path": paths["areas"].as_posix(),
            "source_line": row.get("_source_line"),
            "source_line_sha256": row.get("_source_line_sha256"),
            "destination_table": "cartobot_areas",
            "destination_key": {"area": row.get("area"), "slug": slugify(row.get("area"))},
        }
        for row in areas_raw
        if str(row.get("area") or "").casefold() in accepted_area_keys
        and row.get("_source_line") == next(
            (x.get("_source_line") for x in areas_raw
             if str(x.get("area") or "").casefold() == str(row.get("area") or "").casefold()), None
        )
    ]
    death_source_map = [
        {
            "source_path": paths["death-rooms"].as_posix(),
            "source_line": row.get("_source_line"),
            "source_line_sha256": row.get("_source_line_sha256"),
            "destination_table": "cartobot_rooms",
            "destination_key": {"vnum": int(row["vnum"])},
            "contributes_field": "danger",
        }
        for row in raw["death-rooms"] if str(row.get("vnum") or "").isdigit()
    ]
    frontier_source_map = [
        {
            "source_path": paths["unexplored-exit-rooms"].as_posix(),
            "source_line": row.get("_source_line"),
            "source_line_sha256": row.get("_source_line_sha256"),
            "destination_table": "cartobot_rooms",
            "destination_key": {"vnum": int(row["vnum"])},
            "contributes_field": "unexplored",
        }
        for row in raw["unexplored-exit-rooms"] if str(row.get("vnum") or "").isdigit()
    ]
    dashboard_source_map = [
        {
            "source_path": dashboard_path.as_posix(),
            "source_json_pointer": f"/known_passages/{idx}",
            "destination_table": "cartobot_passages",
            "destination_key": {
                "passage_key": "cartobot-passage:" + sha256_bytes(
                    json.dumps(row, sort_keys=True).encode("utf-8")
                )[:32]
            },
        }
        for idx, row in enumerate(dashboard.get("known_passages", []) if isinstance(dashboard, dict) else [])
        if row.get("destination")
    ]
    source_mapping = [
        *area_source_map,
        *room_source_map,
        *exit_source_map,
        *death_source_map,
        *frontier_source_map,
        *mob_source_map,
        *item_source_map,
        *dashboard_source_map,
    ]
    source_manifest["source_to_record"] = source_mapping
    source_manifest["record_counts"] = {k: len(v) for k, v in data.items()}
    source_manifest["source_dispositions"] = source_dispositions
    source_manifest["source_disposition_counts"] = {
        key: sum(1 for item in source_dispositions if item["disposition"] == key)
        for key in sorted({item["disposition"] for item in source_dispositions})
    }
    return data, {
        "files": {k: v for k, v in source_manifest.items() if k not in {"source_to_record", "record_counts", "source_dispositions", "source_disposition_counts"}},
        "source_to_record": source_mapping,
        "source_dispositions": source_dispositions,
        "source_disposition_counts": source_manifest["source_disposition_counts"],
        "record_counts": {k: len(v) for k, v in data.items()},
        "death_room_markers": len(death_vnums),
        "unexplored_exit_room_markers": len(unexplored_vnums),
    }, rejects


def counts(db: BotDatabase) -> dict[str, int]:
    queries = {
        "cartobot_areas": "SELECT COUNT(*) FROM cartobot_areas",
        "cartobot_rooms": "SELECT COUNT(*) FROM cartobot_rooms",
        "cartobot_exits": "SELECT COUNT(*) FROM cartobot_exits",
        "cartobot_mobs": "SELECT COUNT(*) FROM cartobot_mobs",
        "cartobot_items": "SELECT COUNT(*) FROM cartobot_items",
        "cartobot_passages": "SELECT COUNT(*) FROM cartobot_passages",
        "cartobot_snapshots": "SELECT COUNT(*) FROM cartobot_snapshots",
        "cartobot_claims": "SELECT COUNT(*) FROM knowledge_claims WHERE active=1 AND source_table='cartobot_source_bundle'",
        "knowledge_assets": "SELECT COUNT(*) FROM knowledge_assets",
    }
    return {name: int(db.conn.execute(sql).fetchone()[0]) for name, sql in queries.items()}


def ingest(destination: Path, capture_root: Path, bundle_zip: Path, output_dir: Path, source_commit: str) -> dict[str, Any]:
    if destination.exists():
        raise FileExistsError(f"refusing to overwrite destination database: {destination}")
    if not bundle_zip.is_file():
        raise FileNotFoundError(bundle_zip)
    db = BotDatabase(destination)
    db.close()
    backup_path = output_dir / "destination-before-ingestion.db"
    backup = create_database_backup(destination, backup_path)
    db = BotDatabase(destination, require_existing=True, verify_integrity=True)
    try:
        snapshot_data, source_manifest, rejects = build_snapshot(capture_root)
        canonical = json.dumps(snapshot_data, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
        snapshot_hash = sha256_bytes(canonical)
        snapshot_id = "cartobot-capture:" + snapshot_hash[:32]

        bundle_result_1 = import_cartobot_bundle(db, zip_path=bundle_zip, observed_at_utc=0)
        capture_result_1 = import_cartobot_web_snapshot(
            db,
            snapshot_data,
            snapshot_id=snapshot_id,
            content_sha256=snapshot_hash,
            source_state_ts="2026-12-28T20:28:45Z",
        )
        asset_result_1 = import_map_assets(db, capture_root, source_commit=source_commit)

        before_repeat = counts(db)
        bundle_result_2 = import_cartobot_bundle(db, zip_path=bundle_zip, observed_at_utc=0)
        capture_result_2 = import_cartobot_web_snapshot(
            db,
            snapshot_data,
            snapshot_id=snapshot_id,
            content_sha256=snapshot_hash,
            source_state_ts="2026-12-28T20:28:45Z",
        )
        asset_result_2 = import_map_assets(db, capture_root, source_commit=source_commit)
        after_repeat = counts(db)
        stable = before_repeat == after_repeat
        if bundle_result_2["claims_created"] != 0:
            stable = False
        if asset_result_2["counts"].get("inserted", 0) != 0 or asset_result_2["counts"].get("new_version", 0) != 0:
            stable = False
        db.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        integrity = str(db.conn.execute("PRAGMA integrity_check").fetchone()[0])
        foreign_key_violations = [dict(x) for x in db.conn.execute("PRAGMA foreign_key_check")]
        assets = db.list_knowledge_assets(limit=50000)
        asset_mapping = [
            {
                "source_path": row["source_path"],
                "source_sha256": row["source_sha256"],
                "byte_size": row["byte_size"],
                "asset_id": row["asset_id"],
                "area_slug": row["area_slug"],
                "area_name": row["area_name"],
                "room_vnum": row["room_vnum"],
                "location_status": row["location_status"],
            }
            for row in assets
        ]
        report = {
            "status": (
                "ok"
                if integrity.lower() == "ok"
                and not foreign_key_violations
                and stable
                and not rejects
                and not asset_result_1["rejected"]
                and not asset_result_2["rejected"]
                else "blocked"
            ),
            "source": {
                "capture_root": capture_root.as_posix(),
                "capture_source_commit": source_commit,
                "capture_snapshot_sha256": snapshot_hash,
                "capture_manifest": source_manifest,
                "bundle_path": bundle_zip.as_posix(),
                "bundle_sha256": sha256_file(bundle_zip),
                "bundle_bytes": bundle_zip.stat().st_size,
                "bundle_import": bundle_result_1,
            },
            "first_run": {
                "counts": before_repeat,
                "snapshot": capture_result_1,
                "asset_counts": asset_result_1["counts"],
                "asset_rejected": asset_result_1["rejected"],
            },
            "repeat_run": {
                "counts": after_repeat,
                "counts_stable": stable,
                "bundle_claims_created": bundle_result_2["claims_created"],
                "bundle_claims_unchanged": bundle_result_2["claims_unchanged"],
                "expected_no_new_records": (
                    bundle_result_2["claims_created"] == 0
                    and asset_result_2["counts"].get("inserted", 0) == 0
                    and asset_result_2["counts"].get("new_version", 0) == 0
                ),
                "bundle_claims_unchanged": bundle_result_2["claims_unchanged"],
                "snapshot_status": capture_result_2["status"],
                "asset_counts": asset_result_2["counts"],
                "asset_rejected": asset_result_2["rejected"],
            },
            "source_to_record": source_manifest["source_to_record"],
            "asset_to_record": asset_mapping,
            "rejected_records": rejects,
            "integrity_check": integrity,
            "foreign_key_violations": foreign_key_violations,
            "destination": {
                "path": destination.name,
                "bytes": destination.stat().st_size,
                "sha256": sha256_file(destination),
                "backup": backup,
            },
        }
        return report
    except Exception:
        db.close()
        restore_database_backup(backup_path, destination)
        raise
    finally:
        try:
            db.close()
        except Exception:
            pass


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--destination", type=Path, required=True)
    ap.add_argument("--capture-root", type=Path, required=True)
    ap.add_argument("--bundle-zip", type=Path, required=True)
    ap.add_argument("--output-dir", type=Path, required=True)
    ap.add_argument("--source-commit", default="unknown")
    args = ap.parse_args()
    args.output_dir.mkdir(parents=True, exist_ok=True)
    report = ingest(args.destination, args.capture_root, args.bundle_zip, args.output_dir, args.source_commit)
    output = args.output_dir / "ingestion-manifest.json"
    output.write_text(json.dumps(report, indent=2, ensure_ascii=False, sort_keys=True) + "\n", encoding="utf-8")
    print(json.dumps({
        "status": report["status"],
        "counts": report["first_run"]["counts"],
        "repeat_counts_stable": report["repeat_run"]["counts_stable"],
        "bundle_hash": report["source"]["bundle_sha256"],
        "capture_hash": report["source"]["capture_snapshot_sha256"],
        "asset_counts": report["first_run"]["asset_counts"],
        "rejected_count": len(report["rejected_records"]) + len(report["first_run"]["asset_rejected"]),
        "integrity_check": report["integrity_check"],
        "foreign_key_violations": len(report["foreign_key_violations"]),
        "destination_sha256": report["destination"]["sha256"],
        "manifest_path": output.as_posix(),
    }, indent=2, sort_keys=True))
    return 0 if report["status"] == "ok" else 2


if __name__ == "__main__":
    raise SystemExit(main())
