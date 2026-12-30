#!/usr/bin/env python3
"""Read-only structural audit of a Squishums SQLite source database."""
from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
from pathlib import Path
from typing import Any


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def qident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def audit(path: Path) -> dict[str, Any]:
    if not path.is_file():
        raise FileNotFoundError(path)
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    try:
        object_counts = {
            str(row["type"]): int(row["n"])
            for row in con.execute(
                "SELECT type, COUNT(*) AS n FROM sqlite_master GROUP BY type ORDER BY type"
            )
        }
        schema_objects = [
            {
                "type": str(row["type"]),
                "name": str(row["name"]),
                "table_name": str(row["tbl_name"]),
                "sql": row["sql"],
                "sql_sha256": hashlib.sha256(str(row["sql"] or "").encode("utf-8")).hexdigest(),
            }
            for row in con.execute(
                "SELECT type,name,tbl_name,sql FROM sqlite_master ORDER BY type,name"
            )
        ]
        tables = [
            str(row["name"])
            for row in con.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
            )
        ]
        table_reports = []
        for table in tables:
            count = int(con.execute(f"SELECT COUNT(*) FROM {qident(table)}").fetchone()[0])
            columns = [dict(row) for row in con.execute(f"PRAGMA table_info({qident(table)})")]
            foreign_keys = [dict(row) for row in con.execute(f"PRAGMA foreign_key_list({qident(table)})")]
            table_reports.append({
                "table": table,
                "row_count": count,
                "columns": columns,
                "foreign_keys": foreign_keys,
            })
        integrity = str(con.execute("PRAGMA integrity_check").fetchone()[0])
        fk_violations = [dict(row) for row in con.execute("PRAGMA foreign_key_check")]
        names = set(tables)
        empty_focus = {}
        for table in (
            "shops", "shop_items", "cartobot_passages", "ascii_map_connections",
            "gear_swap_history", "gear_want_list", "ascii_maps", "character_inventory_snapshots",
            "character_equipped_gear", "character_inventory_events",
        ):
            empty_focus[table] = (
                int(con.execute(f"SELECT COUNT(*) FROM {qident(table)}").fetchone()[0])
                if table in names else None
            )
        binary_asset_tables = [
            t for t in tables
            if any(token in t.casefold() for token in ("asset", "screenshot", "image_blob", "map_blob"))
        ]
        return {
            "report_version": 1,
            "database_file": path.name,
            "database_bytes": path.stat().st_size,
            "database_sha256": sha256_file(path),
            "sqlite_version": sqlite3.sqlite_version,
            "read_only": True,
            "integrity_check": integrity,
            "foreign_key_violation_count": len(fk_violations),
            "foreign_key_violations": fk_violations,
            "sqlite_master_object_counts": object_counts,
            "sqlite_master_object_count": len(schema_objects),
            "schema_objects": schema_objects,
            "user_table_count": len(tables),
            "table_reports": table_reports,
            "focus_table_counts_or_missing": empty_focus,
            "binary_asset_table_candidates": binary_asset_tables,
            "coverage_boundary": (
                "This report audits the database file only. It does not prove source-capture "
                "completeness, runtime consumers, or map/screenshot binaries stored outside the database."
            ),
        }
    finally:
        con.close()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--database", required=True, type=Path)
    ap.add_argument("--output", type=Path)
    args = ap.parse_args()
    result = audit(args.database)
    rendered = json.dumps(result, indent=2, sort_keys=True) + "\n"
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(rendered, encoding="utf-8")
    print(rendered, end="")
    return 0 if result["integrity_check"].lower() == "ok" and result["foreign_key_violation_count"] == 0 else 2


if __name__ == "__main__":
    raise SystemExit(main())
