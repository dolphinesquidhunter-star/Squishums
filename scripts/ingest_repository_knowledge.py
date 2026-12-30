#!/usr/bin/env python3
"""Ingest the repository Cartobot site capture and build the domain-aware FTS runtime index.

This is an OFFLINE maintenance command. It does not send game commands or use live MUD
credentials. Historical Cartobot data retains its historical/unverified evidence labels.
The existing DB is backed up first; a failed final integrity check restores that backup.

Example:
  python scripts/ingest_repository_knowledge.py --database dod_master_issue2_functional.db
"""
from __future__ import annotations
import argparse
import hashlib
import json
import shutil
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from dod_bot_pkg.db import BotDatabase
from dod_bot_pkg.repository_knowledge import (
    import_cartobot_repository_archive,
    rebuild_search_index,
)
from scripts.build_unified_knowledge_index import (
    build_database_index,
    ingest_repository,
    ingest_repository_refs,
)

def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()

def sqlite_online_backup(source: Path, destination: Path) -> None:
    src = sqlite3.connect(str(source), timeout=60)
    dst = sqlite3.connect(str(destination), timeout=60)
    try:
        src.backup(dst)
        dst.commit()
    finally:
        dst.close()
        src.close()

def verify(path: Path) -> dict[str, Any]:
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=60)
    conn.row_factory = sqlite3.Row
    try:
        integrity = str(conn.execute("PRAGMA integrity_check").fetchone()[0])
        fk = conn.execute("PRAGMA foreign_key_check").fetchall()

        def count(table: str) -> int | None:
            exists = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type IN ('table','view') AND name=?",
                (table,),
            ).fetchone()
            return int(conn.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0]) if exists else None

        counts = {
            table: count(table) for table in (
                "cartobot_repository_sources", "cartobot_repository_records",
                "cartobot_repository_map_assets", "squishums_search_documents",
                "squishums_search_fts", "squishums_query_templates",
                "botbrain_knowledge_index_manifest", "botbrain_knowledge_fts",
                "botbrain_knowledge_binary_assets",
                "botbrain_repository_files", "botbrain_repository_blobs",
                "botbrain_repository_chunks", "botbrain_repository_fts",
                "botbrain_repository_index_state", "botbrain_repository_ref_state",
            )
        }
        source = conn.execute(
            "SELECT COUNT(*) AS tables,COALESCE(SUM(source_rows),0) AS source_rows,"
            "COALESCE(SUM(indexed_rows),0) AS indexed_rows,"
            "COALESCE(SUM(empty_or_nontext_rows),0) AS empty_rows,"
            "COALESCE(SUM(binary_asset_values),0) AS binary_values "
            "FROM botbrain_knowledge_index_manifest"
        ).fetchone()
        database_index = {
            "tables": int(source["tables"]),
            "source_rows": int(source["source_rows"]),
            "indexed_rows": int(source["indexed_rows"]),
            "empty_or_nontext_rows": int(source["empty_rows"]),
            "binary_asset_values": int(source["binary_values"]),
            "binary_asset_blobs": int(counts["botbrain_knowledge_binary_assets"] or 0),
            "binary_assets_complete": int(source["binary_values"]) == int(counts["botbrain_knowledge_binary_assets"] or 0),
            "accounted_rows": int(source["indexed_rows"]) + int(source["empty_rows"]),
            "complete": int(source["source_rows"]) == (
                int(source["indexed_rows"]) + int(source["empty_rows"])
            ),
        }

        repository_state_row = conn.execute(
            "SELECT git_commit,tracked_files,indexed_text_files,indexed_binary_files,"
            "excluded_files,text_chunks,archive_entries,indexed_at_utc "
            "FROM botbrain_repository_index_state WHERE singleton=1"
        ).fetchone()
        active_repository = None
        if repository_state_row:
            active_tracked = int(conn.execute(
                "SELECT COUNT(*) FROM botbrain_repository_files "
                "WHERE source_path NOT LIKE '@gitref/%' AND instr(source_path,'!')=0"
            ).fetchone()[0])
            active_repository = {
                "git_commit": repository_state_row["git_commit"],
                "tracked_files": int(repository_state_row["tracked_files"]),
                "manifest_tracked_files": active_tracked,
                "indexed_text_files": int(repository_state_row["indexed_text_files"]),
                "indexed_binary_files": int(repository_state_row["indexed_binary_files"]),
                "excluded_files": int(repository_state_row["excluded_files"]),
                "text_chunks": int(repository_state_row["text_chunks"]),
                "archive_entries": int(repository_state_row["archive_entries"]),
                "indexed_at_utc": repository_state_row["indexed_at_utc"],
                "complete": int(repository_state_row["tracked_files"]) == active_tracked
                and int(repository_state_row["tracked_files"]) == (
                    int(repository_state_row["indexed_text_files"])
                    + int(repository_state_row["indexed_binary_files"])
                    + int(repository_state_row["excluded_files"])
                ),
            }

        refs = []
        for row in conn.execute(
            "SELECT ref_name,git_commit,tracked_files,indexed_text_files,indexed_binary_files,"
            "excluded_files,text_chunks,archive_entries FROM botbrain_repository_ref_state "
            "ORDER BY ref_name"
        ).fetchall():
            if row["ref_name"] == "HEAD" and active_repository:
                # HEAD is an alias for the checked-out active snapshot, not a separate
                # @gitref/HEAD namespace. Reconcile it against the active file manifest.
                files = active_tracked
                head_matches_active = (
                    row["git_commit"] == active_repository["git_commit"]
                    and int(row["tracked_files"]) == active_repository["tracked_files"]
                    and int(row["indexed_text_files"]) == active_repository["indexed_text_files"]
                    and int(row["indexed_binary_files"]) == active_repository["indexed_binary_files"]
                    and int(row["excluded_files"]) == active_repository["excluded_files"]
                )
                ref_complete = bool(head_matches_active and active_repository["complete"])
            else:
                prefix = f"@gitref/{row['ref_name']}/"
                files = conn.execute(
                    "SELECT COUNT(*) FROM botbrain_repository_files "
                    "WHERE substr(source_path,1,?)=? AND instr(substr(source_path,?), '!')=0",
                    (len(prefix), prefix, len(prefix) + 1),
                ).fetchone()[0]
                ref_complete = (
                    int(row["tracked_files"]) == int(files)
                    and int(row["tracked_files"]) == (
                        int(row["indexed_text_files"]) + int(row["indexed_binary_files"])
                        + int(row["excluded_files"])
                    )
                )
            refs.append({
                "ref_name": row["ref_name"], "git_commit": row["git_commit"],
                "tracked_files": int(row["tracked_files"]),
                "manifest_tracked_files": int(files),
                "indexed_text_files": int(row["indexed_text_files"]),
                "indexed_binary_files": int(row["indexed_binary_files"]),
                "excluded_files": int(row["excluded_files"]),
                "text_chunks": int(row["text_chunks"]),
                "archive_entries": int(row["archive_entries"]),
                "complete": ref_complete,
            })

        assets = conn.execute(
            "SELECT COUNT(*),COALESCE(SUM(byte_size),0),COUNT(DISTINCT content_sha256) "
            "FROM cartobot_repository_map_assets"
        ).fetchone() if counts["cartobot_repository_map_assets"] is not None else (0,0,0)
        repo_status = {
            "active_ref": active_repository,
            "refs": refs,
            "all_refs_complete": bool(active_repository and active_repository["complete"])
                and all(item["complete"] for item in refs),
            "branch_ref_count": len(refs),
            "distinct_commit_count": len({item["git_commit"] for item in refs}),
            "repository_files_total": int(counts["botbrain_repository_files"] or 0),
            "repository_blobs_total": int(counts["botbrain_repository_blobs"] or 0),
            "repository_fts_chunks": int(counts["botbrain_repository_fts"] or 0),
        }
        counts["map_asset_bytes"] = int(assets[1])
        counts["unique_map_asset_hashes"] = int(assets[2])
        return {
            "integrity_check": integrity,
            "foreign_key_violations": len(fk),
            "table_counts": counts,
            "database_index": database_index,
            "repository_index": repo_status,
            "database_bytes": path.stat().st_size,
            "database_sha256": sha256_file(path),
        }
    finally:
        conn.close()

def run(database: Path, repo_root: Path, *, keep_backup: bool = True) -> dict[str, Any]:
    database = database.resolve()
    repo_root = repo_root.resolve()
    if not database.is_file():
        raise FileNotFoundError(database)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    backup = database.with_name(database.name + f".pre-repository-knowledge.{stamp}.bak")
    sqlite_online_backup(database, backup)
    before_hash = sha256_file(backup)
    db = None
    try:
        db = BotDatabase(database, require_existing=True, verify_integrity=True)
        # First build domain-specific records/documents used by runtime decisions.
        archive = import_cartobot_repository_archive(db, root_dir=repo_root)
        search = rebuild_search_index(db)

        # Then cover every table/row in the operational database, every tracked file,
        # archive member and every distinct local/remote Git branch/ref. All variants
        # retain immutable commit/blob/content hashes and exact source provenance.
        database_index = build_database_index(db.conn, force=True)
        repository_index = ingest_repository(db.conn, repo_root)
        repository_refs_index = ingest_repository_refs(
            db.conn, repo_root, include_all_branches=True
        )
        db.conn.commit()
        db.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        db.close()
        db = None
        verification = verify(database)
        if (
            verification["integrity_check"] != "ok"
            or verification["foreign_key_violations"]
            or not verification["database_index"]["complete"]
            or not verification["database_index"]["binary_assets_complete"]
            or not verification["repository_index"]["all_refs_complete"]
        ):
            raise RuntimeError(f"final database verification failed: {verification}")
        result = {
            "status": "PASS",
            "database": database.name,
            "backup": backup.name,
            "backup_sha256": before_hash,
            "archive_ingestion": archive,
            "domain_search_index": search,
            "database_full_text_index": database_index,
            "repository_file_index": repository_index,
            "repository_branch_index": repository_refs_index,
            "verification": verification,
            "evidence_class": "offline_repository_ingestion_no_live_game_actions",
        }
        if not keep_backup:
            backup.unlink(missing_ok=True)
        return result
    except Exception:
        if db is not None:
            try:
                db.close()
            except Exception:
                pass
        shutil.copy2(backup, database)
        raise

def main() -> int:
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--database",required=True,type=Path)
    p.add_argument("--repo-root",default=str(ROOT),type=Path)
    p.add_argument("--remove-backup-on-success",action="store_true")
    a=p.parse_args()
    result=run(a.database,a.repo_root,keep_backup=not a.remove_backup_on_success)
    print(json.dumps(result,indent=2,sort_keys=True))
    return 0

if __name__=="__main__":
    raise SystemExit(main())
