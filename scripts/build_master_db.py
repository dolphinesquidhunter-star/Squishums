"""Reproducible offline master database builder for Squishums (`dod_master.db`).

Builds a complete, standalone, self-contained SQLite knowledge database from all
tracked repository evidence sources (SLIST class skills, `areas.txt`, `egg.txt`
HLIST + 822 help entries, player/empirical/Cartobot bundle claims, 2026-12-28
Cartobot site capture JSONL/DOT/SVG/PNG archive, WorldIntelligence synthesis, and
FTS5 search index + read-only query templates) without requiring Google Drive,
runtime importers, or a live MUD server.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import sqlite3
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Optional

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from dod_bot_pkg.cartobot_importer import (
    import_cartobot_bundle,
    resolve_cartobot_bundle_path,
)
from dod_bot_pkg.db import BotDatabase
from dod_bot_pkg.db_import_verify import sha256_file, verify_staged_database_readonly
from dod_bot_pkg.egg_importer import import_egg_knowledge, resolve_egg_path
from dod_bot_pkg.knowledge import (
    KnowledgeManager,
    seed_cartobot_knowledge,
    seed_empirical_log_knowledge,
    seed_player_knowledge,
)
from dod_bot_pkg.parser import strip_ansi
from dod_bot_pkg.quest_catalog import QuestCatalogManager
from dod_bot_pkg.repository_knowledge import (
    import_cartobot_repository_archive,
    rebuild_search_index,
)
from dod_bot_pkg.skills import import_slist_capture
from dod_bot_pkg.world_intelligence import WorldIntelligenceEngine

BUILD_MANIFEST_VERSION = "squishums_master_db_builder_v1"

_AREA_ROW_RE = re.compile(
    r"^\s*([^|]+?)\s*\|\s*([^|]+?)\s*\|\s*(\d+)\s*\|\s*(\d+)\s*-\s*(\d+)\s*\|\s*$"
)


def parse_areas_txt(areas_text: str) -> dict[str, Any]:
    """Parse `areas.txt` while rejoining wrapped continuation lines and stripping ANSI noise."""
    raw_lines = str(areas_text or "").splitlines()
    logical_rows: list[str] = []
    cur = ""
    for raw in raw_lines:
        clean = strip_ansi(raw)
        # Strip incomplete escape remnants such as trailing '[m'
        clean = re.sub(r"\[[0-9;]*m", "", clean)
        stripped = clean.strip()
        if not stripped:
            continue
        low = stripped.lower()
        if "author" in low and "area" in low and "recommended" in low:
            continue
        if ("-" in stripped or "+" in stripped) and set(stripped) <= set("-+| "):
            continue
        if not cur:
            cur = stripped
        else:
            # Join wrapped mid-word or column fragments without corrupting pipes
            if stripped.startswith("|") or cur.endswith("|") or re.match(r"^\d+\s*-", stripped):
                cur = f"{cur} {stripped}".strip()
            else:
                cur = f"{cur}{stripped}" if cur[-1].isalpha() and stripped[0].islower() else f"{cur} {stripped}"
        if cur.count("|") >= 4 and cur.rstrip().endswith("|"):
            logical_rows.append(cur.strip())
            cur = ""
    if cur:
        logical_rows.append(cur.strip())

    parsed_rows: list[dict[str, Any]] = []
    unparsed_rows: list[str] = []
    for row in logical_rows:
        m = _AREA_ROW_RE.match(row)
        if not m:
            unparsed_rows.append(row)
            continue
        rec_min = int(m.group(4))
        rec_max = int(m.group(5))
        parsed_rows.append(
            {
                "author": re.sub(r"\s+", " ", m.group(1)).strip(),
                "name": re.sub(r"\s+", " ", m.group(2)).strip(),
                "avg_mob_level": int(m.group(3)),
                "rec_min_level": rec_min,
                "rec_max_level": rec_max,
                "level_range": f"{rec_min}-{rec_max}",
                "raw_line": re.sub(r"\s+", " ", row).strip(),
            }
        )

    return {
        "rows_parsed": parsed_rows,
        "unparsed_rows": unparsed_rows,
        "raw_line_count": len(raw_lines),
    }


def import_areas_txt(
    db: BotDatabase,
    *,
    areas_path: Optional[str | Path] = None,
) -> dict[str, Any]:
    """Import all area definitions from `areas.txt` cleanly into `areas`."""
    path = Path(areas_path) if areas_path is not None else (ROOT_DIR / "areas.txt")
    if not path.is_file():
        return {"imported": False, "reason": "file_missing", "path": str(path)}
    raw = path.read_text(encoding="utf-8", errors="replace")
    parsed = parse_areas_txt(raw)
    for row in parsed["rows_parsed"]:
        db.upsert_area(
            name=row["name"],
            raw_line=row["raw_line"],
            level_range=row["level_range"],
            avg_mob_level=row["avg_mob_level"],
            rec_min_level=row["rec_min_level"],
            rec_max_level=row["rec_max_level"],
            author=row["author"],
        )
    distinct_count = int(db.conn.execute("SELECT COUNT(*) FROM areas").fetchone()[0])
    ledger = {
        "imported": True,
        "path": str(path),
        "file_sha256": hashlib.sha256(raw.encode("utf-8", errors="replace")).hexdigest(),
        "rows_parsed": len(parsed["rows_parsed"]),
        "distinct_areas": distinct_count,
        "unparsed_rows": parsed["unparsed_rows"],
    }
    db.set_kv("areas_file_import_ledger", ledger)
    return ledger


def _collect_table_counts(conn: sqlite3.Connection) -> dict[str, int]:
    tables = [
        str(r[0])
        for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' "
            "AND name NOT LIKE 'squishums_search_fts%' ORDER BY name"
        ).fetchall()
    ]
    counts: dict[str, int] = {}
    for t in tables:
        counts[t] = int(conn.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0])
    return counts


def build_master_database(
    output_path: str | Path = ROOT_DIR / "dod_master.db",
    *,
    root_dir: str | Path = ROOT_DIR,
    backup_existing: bool = True,
) -> dict[str, Any]:
    """Deterministically build a verified `dod_master.db` via isolated staging."""
    root = Path(root_dir).resolve()
    target = Path(output_path).resolve()
    target.parent.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix="dod_master_build_") as tmp_dir:
        staged = Path(tmp_dir) / "dod_master.db"
        db = BotDatabase(staged)
        km = KnowledgeManager(db)
        wi = WorldIntelligenceEngine(db)

        player_seed_summary = seed_player_knowledge(km)
        empirical_seed_summary = seed_empirical_log_knowledge(km)
        cartobot_seed_summary = seed_cartobot_knowledge(km)

        slist_path = root / "2026-12-20#23-05-18.txt"
        slist_summary: dict[str, Any] = {"imported": False, "reason": "file_missing"}
        if slist_path.is_file():
            slist_summary = import_slist_capture(db, capture_path=slist_path)
            slist_hash = sha256_file(slist_path)
            if slist_summary.get("imported"):
                db.set_kv(
                    "slist_capture_import_ledger",
                    {
                        "file_hash": slist_hash,
                        "path": slist_path.relative_to(root).as_posix(),
                        "classes": slist_summary.get("classes"),
                        "total_entries": slist_summary.get("total_entries"),
                    },
                )

        areas_summary = import_areas_txt(db, areas_path=root / "areas.txt")

        egg_path = resolve_egg_path(root / "egg.txt")
        egg_summary: dict[str, Any] = {"imported": False, "reason": "file_missing"}
        if egg_path.is_file():
            egg_summary = import_egg_knowledge(
                km,
                egg_path=egg_path,
                run_indexers=True,
                world_intel=wi,
            )

        bundle_path = resolve_cartobot_bundle_path()
        if not bundle_path.exists():
            alt_cartobot_dir = root / "cartobot"
            if alt_cartobot_dir.is_dir():
                bundle_path = alt_cartobot_dir
        bundle_summary: dict[str, Any] = {"imported": False, "reason": "bundle_missing"}
        if bundle_path.exists():
            bundle_summary = import_cartobot_bundle(km, bundle_path=bundle_path)

        repo_archive_summary = import_cartobot_repository_archive(db, root_dir=root)
        quest_catalog_summary = QuestCatalogManager(db).scan_help_topics()
        wi_cartobot_sync = wi.sync_from_cartobot_tables()
        wi_km_sync = wi.sync_to_knowledge_manager(km)
        db.set_kv("knowledge_world_intel_synced_v1", True)

        search_summary = rebuild_search_index(db)

        asset_breakdown = {
            str(r["asset_type"]): {
                "count": int(r["n"]),
                "bytes": int(r["b"] or 0),
            }
            for r in db.conn.execute(
                "SELECT asset_type, COUNT(*) AS n, COALESCE(SUM(byte_size), 0) AS b "
                "FROM cartobot_repository_map_assets GROUP BY asset_type ORDER BY asset_type"
            ).fetchall()
        }
        seller_breakdown = {
            str(r["seller_category"]): int(r["n"])
            for r in db.conn.execute(
                "SELECT seller_category, COUNT(*) AS n FROM cartobot_items "
                "GROUP BY seller_category ORDER BY seller_category"
            ).fetchall()
        }
        table_counts = _collect_table_counts(db.conn)

        manifest = {
            "builder_version": BUILD_MANIFEST_VERSION,
            "built_at_epoch": round(time.time(), 3),
            "source_root": str(root),
            "player_seed_summary": player_seed_summary,
            "empirical_seed_summary": empirical_seed_summary,
            "cartobot_seed_summary": cartobot_seed_summary,
            "slist_summary": slist_summary,
            "areas_summary": areas_summary,
            "egg_summary": egg_summary,
            "cartobot_bundle_summary": {
                k: v
                for k, v in bundle_summary.items()
                if k != "claim_ids"
            },
            "cartobot_repository_summary": repo_archive_summary,
            "quest_catalog_summary": quest_catalog_summary,
            "world_intel_cartobot_sync": wi_cartobot_sync,
            "world_intel_km_sync": wi_km_sync,
            "search_index_summary": search_summary,
            "map_asset_breakdown": asset_breakdown,
            "cartobot_item_seller_categories": seller_breakdown,
            "table_counts": table_counts,
        }
        db.set_kv("master_db_build_manifest", manifest)
        db.conn.commit()
        try:
            db.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            db.conn.execute("PRAGMA journal_mode = DELETE")
            db.conn.commit()
        except sqlite3.Error:
            pass
        db.close()

        staged_verify = verify_staged_database_readonly(staged)
        if not staged_verify.get("ok"):
            raise RuntimeError(
                f"Staged master DB failed read-only verification: {staged_verify.get('error')}"
            )

        backup_path: Optional[Path] = None
        if target.exists():
            if backup_existing:
                backup_path = target.with_name(f"{target.name}.bak.{int(time.time())}")
                shutil.copy2(target, backup_path)
            for aux in (
                target.with_name(f"{target.name}-wal"),
                target.with_name(f"{target.name}-shm"),
            ):
                if aux.is_file():
                    aux.unlink()
        shutil.copy2(staged, target)

    final_verify = verify_staged_database_readonly(target)
    if not final_verify.get("ok"):
        raise RuntimeError(
            f"Final master DB failed read-only verification: {final_verify.get('error')}"
        )

    return {
        "ok": True,
        "output_path": str(target),
        "backup_path": str(backup_path) if backup_path else None,
        "verification": final_verify,
        "manifest": manifest,
    }


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Deterministically build and verify standalone Squishums dod_master.db"
    )
    parser.add_argument(
        "--output",
        default=str(ROOT_DIR / "dod_master.db"),
        help="Destination SQLite file path (default: dod_master.db)",
    )
    parser.add_argument(
        "--root",
        default=str(ROOT_DIR),
        help="Repository root directory containing source evidence files",
    )
    parser.add_argument(
        "--no-backup",
        action="store_true",
        help="Do not create a .bak copy if destination already exists",
    )
    parser.add_argument(
        "--report-json",
        default=None,
        help="Optional path to write full verification JSON report",
    )
    args = parser.parse_args(argv)

    result = build_master_database(
        output_path=args.output,
        root_dir=args.root,
        backup_existing=not bool(args.no_backup),
    )
    if args.report_json:
        Path(args.report_json).write_text(
            json.dumps(result, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
    print(
        json.dumps(
            {
                "ok": result["ok"],
                "output_path": result["output_path"],
                "verification": result["verification"],
                "search_index_summary": result["manifest"]["search_index_summary"],
                "map_asset_breakdown": result["manifest"]["map_asset_breakdown"],
                "cartobot_item_seller_categories": result["manifest"]["cartobot_item_seller_categories"],
            },
            indent=2,
            sort_keys=True,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
