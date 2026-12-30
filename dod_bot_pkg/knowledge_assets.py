"""Persistent storage and retrieval for Cartobot map and screenshot assets.

The importer is deliberately conservative: an area association is made only when
an exact Cartobot area slug appears in the repository path; room associations are
made only when an explicit room/vnum token matches an existing Cartobot room.
No room mapping is inferred from a floor number or from visual proximity.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import mimetypes
import re
import sqlite3
import struct
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, Optional

from dod_bot_pkg.db import BotDatabase

SUPPORTED_EXTENSIONS = {".dot", ".svg", ".png"}
MAX_ASSET_BYTES = 64 * 1024 * 1024


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _png_dimensions(data: bytes) -> tuple[int, int]:
    if len(data) < 24 or data[:8] != b"\x89PNG\r\n\x1a\n" or data[12:16] != b"IHDR":
        raise ValueError("invalid PNG signature or missing IHDR")
    width, height = struct.unpack(">II", data[16:24])
    if not width or not height:
        raise ValueError("PNG has zero width or height")
    return width, height


def _svg_metadata(data: bytes) -> dict[str, Any]:
    root = ET.fromstring(data)
    if root.tag.rsplit("}", 1)[-1].lower() != "svg":
        raise ValueError("SVG root element is not <svg>")

    def numeric(value: Optional[str]) -> Optional[float]:
        if not value:
            return None
        match = re.match(r"^\s*([0-9]+(?:\.[0-9]+)?)", value)
        return float(match.group(1)) if match else None

    view_box = root.attrib.get("viewBox") or root.attrib.get("viewbox")
    result: dict[str, Any] = {
        "width": numeric(root.attrib.get("width")),
        "height": numeric(root.attrib.get("height")),
        "view_box": view_box,
    }
    if view_box:
        values = [float(x) for x in re.split(r"[ ,]+", view_box.strip()) if x]
        if len(values) == 4:
            result["view_box_width"] = values[2]
            result["view_box_height"] = values[3]
    return result


def _dot_metadata(data: bytes) -> dict[str, Any]:
    text = data.decode("utf-8")
    if not re.search(r"\b(?:di)?graph\b", text, re.IGNORECASE):
        raise ValueError("DOT source does not contain a graph declaration")
    # Counts are descriptive only; they do not imply room-vnum relationships.
    node_count = len(re.findall(r"(?m)^\s*[^/\s{}][^;{}]*\[[^\]]*\]\s*;?", text))
    edge_count = len(re.findall(r"(?m)\s(?:--|->)\s", text))
    return {"node_statement_count": node_count, "edge_statement_count": edge_count}


def _location_from_path(
    relative_path: str,
    area_by_slug: dict[str, str],
    room_vnums: set[int],
) -> dict[str, Any]:
    path = Path(relative_path)
    parts = path.parts
    slug: Optional[str] = None
    if len(parts) >= 3 and parts[0].lower() == "maps" and parts[1].lower() == "screenshots":
        slug = parts[2].lower()
    elif len(parts) >= 3 and parts[0].lower() == "maps" and parts[1].lower() == "visual":
        slug = path.stem.lower()
    elif len(parts) >= 2 and parts[0].lower() == "maps":
        slug = path.stem.lower()
    if slug in {"all_area_maps", "all-areas", "index", "overview"}:
        slug = None
    area_name = area_by_slug.get(slug or "")
    explicit_room = re.search(r"(?:room|vnum)[_-]?(\d+)", relative_path, re.IGNORECASE)
    room_vnum = int(explicit_room.group(1)) if explicit_room else None
    if room_vnum is not None and room_vnum not in room_vnums:
        room_vnum = None
    if area_name and room_vnum is not None:
        status = "exact_area_and_room"
    elif area_name:
        status = "exact_area_room_unspecified"
    else:
        status = "unresolved"
        slug = None
    return {
        "area_slug": slug if area_name else None,
        "area_name": area_name,
        "room_vnum": room_vnum,
        "location_status": status,
    }


def _load_location_index(db: BotDatabase) -> tuple[dict[str, str], set[int]]:
    tables = {
        str(row["name"])
        for row in db.conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }
    area_by_slug: dict[str, str] = {}
    if "cartobot_areas" in tables:
        for row in db.conn.execute("SELECT area, slug FROM cartobot_areas"):
            slug = str(row["slug"] or "").strip().lower()
            area = str(row["area"] or "").strip()
            if slug and area:
                area_by_slug[slug] = area
    room_vnums: set[int] = set()
    if "cartobot_rooms" in tables:
        room_vnums = {
            int(row["vnum"])
            for row in db.conn.execute("SELECT vnum FROM cartobot_rooms WHERE vnum IS NOT NULL")
        }
    return area_by_slug, room_vnums


def create_database_backup(destination_database: Path, backup_path: Path) -> dict[str, Any]:
    destination_database = destination_database.resolve()
    backup_path = backup_path.resolve()
    if destination_database == backup_path:
        raise ValueError("backup path must differ from destination database")
    if not destination_database.is_file():
        raise FileNotFoundError(destination_database)
    backup_path.parent.mkdir(parents=True, exist_ok=True)
    if backup_path.exists():
        raise FileExistsError(f"refusing to overwrite existing backup: {backup_path}")
    source = sqlite3.connect(f"file:{destination_database}?mode=ro", uri=True)
    backup = sqlite3.connect(backup_path)
    try:
        source.backup(backup)
        backup.commit()
    finally:
        backup.close()
        source.close()
    return {
        "backup_path": str(backup_path),
        "backup_bytes": backup_path.stat().st_size,
        "backup_sha256": _sha256(backup_path.read_bytes()),
    }


def restore_database_backup(backup_path: Path, destination_database: Path) -> dict[str, Any]:
    backup_path = backup_path.resolve()
    destination_database = destination_database.resolve()
    if backup_path == destination_database:
        raise ValueError("backup and destination paths must differ")
    if not backup_path.is_file() or not destination_database.is_file():
        raise FileNotFoundError("backup and existing destination database must both exist")
    backup = sqlite3.connect(f"file:{backup_path}?mode=ro", uri=True)
    destination = sqlite3.connect(destination_database)
    try:
        backup.backup(destination)
        destination.commit()
        integrity = str(destination.execute("PRAGMA integrity_check").fetchone()[0])
    finally:
        destination.close()
        backup.close()
    return {
        "restored_from": str(backup_path),
        "destination": str(destination_database),
        "destination_sha256": _sha256(destination_database.read_bytes()),
        "integrity_check": integrity,
    }


def import_map_assets(
    db: BotDatabase,
    capture_root: Path,
    *,
    source_commit: Optional[str] = None,
) -> dict[str, Any]:
    """Ingest every .dot/.svg/.png under the capture's maps directory.

    Existing identical (path, sha256) records are left untouched. Changed bytes at
    the same path create a new immutable asset version. Invalid files are reported
    individually and do not abort other files.
    """
    capture_root = capture_root.resolve()
    maps_root = capture_root / "maps"
    if not maps_root.is_dir():
        raise FileNotFoundError(f"maps directory missing under capture root: {maps_root}")
    files = sorted(
        path for path in maps_root.rglob("*")
        if path.is_file() and path.suffix.lower() in SUPPORTED_EXTENSIONS
    )
    if not files:
        raise ValueError(f"no supported map/screenshot assets found under {maps_root}")

    area_by_slug, room_vnums = _load_location_index(db)
    screenshot_metadata: dict[str, dict[str, Any]] = {}
    screenshot_manifest = maps_root / "screenshots" / "manifest.json"
    if screenshot_manifest.is_file():
        manifest_payload = json.loads(screenshot_manifest.read_text(encoding="utf-8"))
        for area in manifest_payload.get("areas", []):
            area_slug = str(area.get("area_slug") or "").strip().lower()
            for shot in area.get("screenshots", []):
                try:
                    rel = Path(str(shot.get("file") or "")).relative_to(
                        "knowledge/cartobot/site-capture/2026-12-28"
                    ).as_posix()
                except ValueError:
                    continue
                heading = str(shot.get("heading") or "")
                floor_match = re.search(r"\bfloor\s+(-?\d+)", heading, re.IGNORECASE)
                region_match = re.search(r"\bRegion\s+(\d+)", heading, re.IGNORECASE)
                screenshot_metadata[rel] = {
                    "area_slug_from_manifest": area_slug,
                    "source_url": shot.get("source_url") or area.get("source_url"),
                    "panel": shot.get("panel"),
                    "heading": heading,
                    "region": int(region_match.group(1)) if region_match else None,
                    "floor": int(floor_match.group(1)) if floor_match else None,
                }
    records: list[dict[str, Any]] = []
    rejected: list[dict[str, str]] = []
    counts = {"inserted": 0, "new_version": 0, "unchanged": 0}
    with db.conn:
        for path in files:
            relative_path = path.relative_to(capture_root).as_posix()
            try:
                data = path.read_bytes()
                if len(data) > MAX_ASSET_BYTES:
                    raise ValueError(f"asset exceeds {MAX_ASSET_BYTES} byte safety limit")
                if not data:
                    raise ValueError("empty asset")
                extension = path.suffix.lower()
                if extension == ".png":
                    width, height = _png_dimensions(data)
                    media_type = "image/png"
                    metadata = {"width": width, "height": height}
                elif extension == ".svg":
                    metadata = _svg_metadata(data)
                    width = int(metadata["width"]) if metadata.get("width") is not None else None
                    height = int(metadata["height"]) if metadata.get("height") is not None else None
                    media_type = "image/svg+xml"
                else:
                    metadata = _dot_metadata(data)
                    width = height = None
                    media_type = "text/vnd.graphviz"
                source_sha = _sha256(data)
                location = _location_from_path(relative_path, area_by_slug, room_vnums)
                asset_id = "asset:" + hashlib.sha256(
                    (relative_path + "\0" + source_sha).encode("utf-8")
                ).hexdigest()[:40]
                metadata.update({
                    "source_path": relative_path,
                    "source_sha256": source_sha,
                    "byte_size": len(data),
                    "location_status": location["location_status"],
                })
                if relative_path in screenshot_metadata:
                    metadata["screenshot_manifest"] = screenshot_metadata[relative_path]
                    # Only use the manifest slug when it matches the path-derived slug.
                    manifest_slug = screenshot_metadata[relative_path].get("area_slug_from_manifest")
                    if (
                        location.get("area_slug")
                        and manifest_slug == location.get("area_slug")
                        and screenshot_metadata[relative_path].get("panel") is not None
                        and screenshot_metadata[relative_path].get("floor") is not None
                    ):
                        location["location_status"] = "exact_area_region_floor_panel"
                        metadata["location_status"] = location["location_status"]
                result = db.upsert_knowledge_asset(
                    asset_id=asset_id,
                    source_path=relative_path,
                    source_sha256=source_sha,
                    content=data,
                    media_type=media_type,
                    asset_format=extension[1:],
                    provenance="repository_asset",
                    area_slug=location["area_slug"],
                    area_name=location["area_name"],
                    room_vnum=location["room_vnum"],
                    location_status=location["location_status"],
                    width=width,
                    height=height,
                    metadata=metadata,
                    source_commit=source_commit,
                    commit=False,
                )
                counts[result["status"]] += 1
                records.append({
                    "source_path": relative_path,
                    "source_sha256": source_sha,
                    "byte_size": len(data),
                    "asset_id": result["asset_id"],
                    "status": result["status"],
                    "media_type": media_type,
                    "format": extension[1:],
                    **location,
                })
            except Exception as exc:
                rejected.append({"source_path": relative_path, "reason": f"{type(exc).__name__}: {exc}"})
    retrieved_count = int(db.conn.execute("SELECT COUNT(*) FROM knowledge_assets").fetchone()[0])
    return {
        "capture_root_name": capture_root.name,
        "source_commit": source_commit,
        "files_discovered": len(files),
        "counts": counts,
        "rejected_count": len(rejected),
        "rejected": rejected,
        "records": records,
        "destination_asset_count": retrieved_count,
        "manifest_note": "Every accepted asset maps source relative path + exact SHA-256 to a BLOB record. Area links require an exact indexed slug; room links require an explicit room/vnum token that exists in cartobot_rooms.",
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--destination-database", type=Path, required=True)
    parser.add_argument("--capture-root", type=Path, required=True,
                        help="Root of a capture that contains a maps/ directory")
    parser.add_argument("--backup-output", type=Path, required=True,
                        help="New, non-existing backup path; it is never overwritten")
    parser.add_argument("--manifest-output", type=Path, required=True)
    parser.add_argument("--source-commit")
    parser.add_argument("--restore-backup", action="store_true",
                        help="Restore destination from --backup-output and exit")
    args = parser.parse_args()
    if args.restore_backup:
        result = restore_database_backup(args.backup_output, args.destination_database)
        print(json.dumps(result, indent=2, sort_keys=True))
        return 0 if result["integrity_check"].lower() == "ok" else 2

    backup_summary = create_database_backup(args.destination_database, args.backup_output)
    try:
        db = BotDatabase(args.destination_database, require_existing=True, verify_integrity=True)
        try:
            result = import_map_assets(db, args.capture_root, source_commit=args.source_commit)
        finally:
            db.close()
    except Exception:
        # Restore the isolated destination automatically on an aborted import.
        restore_database_backup(args.backup_output, args.destination_database)
        raise

    report = {"backup": backup_summary, "result": result}
    rendered = json.dumps(report, indent=2, sort_keys=True) + "\n"
    args.manifest_output.parent.mkdir(parents=True, exist_ok=True)
    args.manifest_output.write_text(rendered, encoding="utf-8")
    print(rendered, end="")
    return 0 if result["rejected_count"] == 0 else 2


if __name__ == "__main__":
    raise SystemExit(main())
