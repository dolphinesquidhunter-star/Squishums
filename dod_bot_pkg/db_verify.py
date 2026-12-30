"""Read-only verifier for an existing Squishums SQLite database; no extraction or mutation."""
from __future__ import annotations
import argparse
import hashlib
import json
import re
import sqlite3
import sys
from pathlib import Path
from typing import Any, Optional
from dod_bot_pkg.db import SCHEMA_SQL, inspect_sqlite_readonly

SQLITE_MAGIC = b"SQLite format 3\\x00"
CORE_SQUISHUMS_TABLES = frozenset({"character_state","raw_logs","command_log","rooms","room_exits","bot_kv","skills","help_topics"})


def extract_schema_table_names() -> set[str]:
    return set(re.findall(r"CREATE TABLE IF NOT EXISTS\\s+([A-Za-z0-9_]+)", SCHEMA_SQL))


def sha256_file(file_path: Path) -> str:
    h = hashlib.sha256()
    with file_path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()

def verify_staged_database_readonly(db_path: str | Path) -> dict[str, Any]:
    """Strictly read-only verify SQLite magic, quick/full integrity, and Squishums schema."""
    path = Path(db_path)
    if not path.is_file():
        return {"ok": False, "error": f"Staged database file not found: {path}"}

    size_bytes = int(path.stat().st_size)
    if size_bytes < 100:
        return {"ok": False, "error": f"File is too small ({size_bytes} bytes) to be a valid SQLite database."}

    with path.open("rb") as fh:
        header = fh.read(len(SQLITE_MAGIC))
    if header != SQLITE_MAGIC:
        return {"ok": False, "error": "File does not have a valid SQLite format 3 header."}

    ro_summary = inspect_sqlite_readonly(path)
    if not ro_summary.get("ok"):
        return {
            "ok": False,
            "error": ro_summary.get("error") or "Read-only quick_check failed.",
            "readonly_summary": ro_summary,
        }

    resolved = path.resolve()
    uri_base = resolved.as_uri()
    conn: Optional[sqlite3.Connection] = None
    integrity_check = "unknown"
    tables: set[str] = set()
    try:
        try:
            conn = sqlite3.connect(f"{uri_base}?mode=ro", uri=True, timeout=2.0)
        except sqlite3.Error:
            conn = sqlite3.connect(f"{uri_base}?mode=ro&immutable=1", uri=True, timeout=2.0)
        conn.execute("PRAGMA query_only = ON;")
        ic_row = conn.execute("PRAGMA integrity_check").fetchone()
        integrity_check = str(ic_row[0]) if ic_row else "unknown"
        if integrity_check.lower() != "ok":
            return {
                "ok": False,
                "error": f"PRAGMA integrity_check failed: {integrity_check}",
                "integrity_check": integrity_check,
                "readonly_summary": ro_summary,
            }
        tables = {
            str(r[0])
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
    except sqlite3.Error as exc:
        return {
            "ok": False,
            "error": f"Read-only SQLite verification error: {exc}",
            "readonly_summary": ro_summary,
        }
    finally:
        if conn is not None:
            conn.close()

    expected_tables = extract_schema_table_names()
    missing_core_tables = sorted(CORE_SQUISHUMS_TABLES - tables)
    matching_schema_tables = sorted(expected_tables & tables)
    wal_candidate = path.with_name(f"{path.name}-wal")
    shm_candidate = path.with_name(f"{path.name}-shm")

    if missing_core_tables:
        return {
            "ok": False,
            "error": (
                "SQLite file passed integrity checks, but is missing core Squishums tables: "
                + ", ".join(missing_core_tables)
            ),
            "integrity_check": integrity_check,
            "table_count": len(tables),
            "missing_core_tables": missing_core_tables,
            "readonly_summary": ro_summary,
        }

    return {
        "ok": True,
        "db_path": str(path),
        "size_bytes": size_bytes,
        "sha256": sha256_file(path),
        "wal_present": wal_candidate.is_file(),
        "wal_size_bytes": int(wal_candidate.stat().st_size) if wal_candidate.is_file() else 0,
        "shm_present": shm_candidate.is_file(),
        "quick_check": ro_summary.get("quick_check", "ok"),
        "integrity_check": integrity_check,
        "table_count": len(tables),
        "expected_schema_table_count": len(expected_tables),
        "matching_schema_table_count": len(matching_schema_tables),
        "missing_core_tables": missing_core_tables,
        "readonly_summary": ro_summary,
    }



def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Verify an existing SQLite database without modifying it.")
    parser.add_argument("--verify-staged", required=True, help="Path to an existing .db file")
    args = parser.parse_args(argv)
    result = verify_staged_database_readonly(args.verify_staged)
    print(json.dumps(result))
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
