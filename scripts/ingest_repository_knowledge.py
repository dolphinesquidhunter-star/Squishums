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
    try:
        integrity = str(conn.execute("PRAGMA integrity_check").fetchone()[0])
        fk = conn.execute("PRAGMA foreign_key_check").fetchall()
        counts = {}
        for table in (
            "cartobot_repository_sources", "cartobot_repository_records",
            "cartobot_repository_map_assets", "squishums_search_documents",
            "squishums_search_fts", "squishums_query_templates",
        ):
            exists = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type IN ('table','view') AND name=?",
                (table,),
            ).fetchone()
            counts[table] = int(conn.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0]) if exists else None
        assets = conn.execute(
            "SELECT COUNT(*),COALESCE(SUM(byte_size),0),COUNT(DISTINCT content_sha256) "
            "FROM cartobot_repository_map_assets"
        ).fetchone() if counts["cartobot_repository_map_assets"] is not None else (0,0,0)
        counts["map_asset_bytes"] = int(assets[1])
        counts["unique_map_asset_hashes"] = int(assets[2])
        return {"integrity_check": integrity, "foreign_key_violations": len(fk),
                "table_counts": counts, "database_bytes": path.stat().st_size,
                "database_sha256": sha256_file(path)}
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
        if verification["integrity_check"] != "ok" or verification["foreign_key_violations"]:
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
