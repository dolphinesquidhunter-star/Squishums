"""Read-only staging verifier and safe archive extractor for imported SQLite DBs.

Strictly non-mutating: inspects staged `.db` files using SQLite URI `?mode=ro`
and `PRAGMA query_only = ON`, validates the SQLite 3 magic header, runs
`PRAGMA quick_check` and `PRAGMA integrity_check`, checks core Squishums
schema compatibility against `dod_bot_pkg.db.SCHEMA_SQL`, and extracts `.zip`
archives only within a confined staging directory.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import sqlite3
import sys
import zipfile
from pathlib import Path
from typing import Any, Optional

from dod_bot_pkg.db import SCHEMA_SQL, inspect_sqlite_readonly

SQLITE_MAGIC = b"SQLite format 3\x00"
MAX_ARCHIVE_UNCOMPRESSED_BYTES = 512 * 1024 * 1024  # 512 MiB safety cap
CORE_SQUISHUMS_TABLES = frozenset(
    {
        "character_state",
        "raw_logs",
        "command_log",
        "rooms",
        "room_exits",
        "bot_kv",
        "skills",
        "help_topics",
    }
)


def extract_schema_table_names() -> set[str]:
    """Return every table name declared in `dod_bot_pkg.db.SCHEMA_SQL`."""
    return set(re.findall(r"CREATE TABLE IF NOT EXISTS\s+([A-Za-z0-9_]+)", SCHEMA_SQL))


def sha256_file(file_path: Path) -> str:
    h = hashlib.sha256()
    with file_path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def extract_db_archive_safely(archive_path: str | Path, staging_dir: str | Path) -> dict[str, Any]:
    """Safely extract SQLite database files from a `.zip` into `staging_dir`.

    Prevents zip-slip path traversal and enforces total uncompressed size caps.
    """
    src = Path(archive_path)
    dst_root = Path(staging_dir).resolve()
    dst_root.mkdir(parents=True, exist_ok=True)

    if not src.is_file():
        return {"ok": False, "error": f"Archive file does not exist: {src}"}

    try:
        with zipfile.ZipFile(src, "r") as zf:
            infos = [info for info in zf.infolist() if not info.is_dir()]
            total_size = sum(max(0, int(info.file_size)) for info in infos)
            if total_size > MAX_ARCHIVE_UNCOMPRESSED_BYTES:
                return {
                    "ok": False,
                    "error": f"Archive uncompressed size ({total_size} bytes) exceeds 512 MiB cap.",
                }

            db_candidates: list[tuple[zipfile.ZipInfo, Path]] = []
            aux_candidates: list[tuple[zipfile.ZipInfo, Path]] = []

            for info in infos:
                # Reject absolute paths or traversal segments inside zip members
                norm_name = info.filename.replace("\\", "/")
                parts = [p for p in norm_name.split("/") if p and p != "."]
                if norm_name.startswith("/") or ".." in parts or not parts:
                    return {"ok": False, "error": f"Unsafe archive entry path rejected: {info.filename}"}

                leaf = parts[-1]
                leaf_low = leaf.lower()
                if leaf_low.endswith((".db", ".sqlite", ".sqlite3")):
                    target = (dst_root / leaf).resolve()
                    if target.parent != dst_root:
                        return {"ok": False, "error": f"Unsafe target path rejected: {leaf}"}
                    db_candidates.append((info, target))
                elif leaf_low.endswith((".db-wal", ".db-shm")):
                    target = (dst_root / leaf).resolve()
                    if target.parent != dst_root:
                        return {"ok": False, "error": f"Unsafe auxiliary path rejected: {leaf}"}
                    aux_candidates.append((info, target))

            if not db_candidates:
                return {"ok": False, "error": "Archive does not contain a .db or .sqlite file."}

            # Prefer dod_master.db explicitly if multiple .db files exist
            db_candidates.sort(
                key=lambda item: (
                    0 if item[1].name.lower() == "dod_master.db" else 1,
                    -int(item[0].file_size),
                )
            )
            chosen_info, chosen_raw_path = db_candidates[0]
            canonical_db_path = dst_root / "dod_master.db"
            with zf.open(chosen_info, "r") as src_fh, canonical_db_path.open("wb") as out_fh:
                shutil.copyfileobj(src_fh, out_fh, length=1024 * 1024)

            chosen_base_low = chosen_raw_path.name.lower()
            wal_path: Optional[Path] = None
            shm_path: Optional[Path] = None
            for aux_info, aux_raw_path in aux_candidates:
                aux_low = aux_raw_path.name.lower()
                if aux_low == f"{chosen_base_low}-wal" or aux_low == "dod_master.db-wal":
                    wal_path = dst_root / "dod_master.db-wal"
                    with zf.open(aux_info, "r") as src_fh, wal_path.open("wb") as out_fh:
                        shutil.copyfileobj(src_fh, out_fh, length=1024 * 1024)
                elif aux_low == f"{chosen_base_low}-shm" or aux_low == "dod_master.db-shm":
                    shm_path = dst_root / "dod_master.db-shm"
                    with zf.open(aux_info, "r") as src_fh, shm_path.open("wb") as out_fh:
                        shutil.copyfileobj(src_fh, out_fh, length=1024 * 1024)

            return {
                "ok": True,
                "db_path": str(canonical_db_path),
                "source_member": chosen_info.filename,
                "wal_path": str(wal_path) if wal_path else None,
                "shm_path": str(shm_path) if shm_path else None,
            }
    except zipfile.BadZipFile as exc:
        return {"ok": False, "error": f"Invalid or corrupted .zip archive: {exc}"}
    except OSError as exc:
        return {"ok": False, "error": f"Failed reading archive: {exc}"}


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


def consolidate_staged_wal_snapshot(db_path: str | Path) -> dict[str, Any]:
    """Merge non-empty staged -wal pages into staged DB using SQLite WAL checkpoint.

    Operates strictly on an isolated staging copy. When no non-empty -wal exists,
    performs zero writes so the staged DB remains byte-identical to the source.
    """
    path = Path(db_path)
    if not path.is_file():
        return {"ok": False, "error": f"Staged database file not found: {path}"}

    with path.open("rb") as fh:
        if fh.read(len(SQLITE_MAGIC)) != SQLITE_MAGIC:
            return {"ok": False, "error": "File does not have a valid SQLite format 3 header."}

    source_sha256 = sha256_file(path)
    wal_path = path.with_name(f"{path.name}-wal")
    shm_path = path.with_name(f"{path.name}-shm")
    wal_size = int(wal_path.stat().st_size) if wal_path.is_file() else 0

    if wal_size <= 0:
        return {
            "ok": True,
            "wal_checkpointed": False,
            "source_sha256": source_sha256,
            "source_wal_sha256": None,
            "snapshot_sha256": source_sha256,
        }

    source_wal_sha256 = sha256_file(wal_path)
    # Remove cross-platform -shm if present in staging so SQLite rebuilds index cleanly from -wal
    if shm_path.is_file():
        shm_path.unlink()

    conn: Optional[sqlite3.Connection] = None
    try:
        conn = sqlite3.connect(str(path), timeout=5.0)
        row = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        busy = int(row[0]) if row else 1
        conn.commit()
        conn.close()
        conn = None
        if busy != 0:
            return {"ok": False, "error": "SQLite wal_checkpoint(TRUNCATE) could not flush all frames."}
    except sqlite3.Error as exc:
        return {"ok": False, "error": f"Failed snapshotting staged WAL database: {exc}"}
    finally:
        if conn is not None:
            conn.close()

    for leftover in (wal_path, shm_path):
        if leftover.is_file() and leftover.stat().st_size == 0:
            leftover.unlink()

    return {
        "ok": True,
        "wal_checkpointed": True,
        "source_sha256": source_sha256,
        "source_wal_sha256": source_wal_sha256,
        "snapshot_sha256": sha256_file(path),
    }


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Verify staged SQLite database read-only.")
    parser.add_argument("--verify-staged", default=None, help="Path to staged .db file")
    parser.add_argument(
        "--consolidate-wal",
        action="store_true",
        help="Checkpoint any staged non-empty -wal into the staged DB before verifying read-only",
    )
    parser.add_argument(
        "--extract-zip",
        nargs=2,
        metavar=("ZIP_PATH", "STAGING_DIR"),
        default=None,
        help="Safely extract .zip into staging dir and verify extracted DB",
    )
    args = parser.parse_args(argv)

    if args.extract_zip:
        ext = extract_db_archive_safely(args.extract_zip[0], args.extract_zip[1])
        if not ext.get("ok"):
            print(json.dumps(ext))
            return 1
        snap = consolidate_staged_wal_snapshot(ext["db_path"]) if args.consolidate_wal else None
        if snap is not None and not snap.get("ok"):
            print(json.dumps(snap))
            return 1
        res = verify_staged_database_readonly(ext["db_path"])
        res["extracted"] = ext
        if snap is not None:
            res["wal_snapshot"] = snap
        print(json.dumps(res))
        return 0 if res.get("ok") else 1

    if args.verify_staged:
        snap = consolidate_staged_wal_snapshot(args.verify_staged) if args.consolidate_wal else None
        if snap is not None and not snap.get("ok"):
            print(json.dumps(snap))
            return 1
        res = verify_staged_database_readonly(args.verify_staged)
        if snap is not None:
            res["wal_snapshot"] = snap
        print(json.dumps(res))
        return 0 if res.get("ok") else 1

    parser.print_help(sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
