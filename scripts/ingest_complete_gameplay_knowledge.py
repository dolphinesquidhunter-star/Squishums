"""Build the complete offline gameplay knowledge corpus before repository indexing."""
from __future__ import annotations
import argparse, json, shutil, sqlite3, sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
ROOT=Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path: sys.path.insert(0,str(ROOT))
from dod_bot_pkg.db import BotDatabase
from dod_bot_pkg.egg_importer import import_egg_knowledge
from dod_bot_pkg.slist_importer import import_slist_capture
from dod_bot_pkg.unparsed_segment_dispositions import disposition_unparsed_segments
from scripts.ingest_repository_knowledge import run as ingest_repository

def _backup(source:Path,destination:Path)->None:
    src=sqlite3.connect(str(source),timeout=60); dst=sqlite3.connect(str(destination),timeout=60)
    try: src.backup(dst); dst.commit()
    finally: dst.close(); src.close()
def _restore(source:Path,destination:Path)->None:
    shutil.copy2(source,destination)
    for suffix in ("-wal","-shm"): Path(str(destination)+suffix).unlink(missing_ok=True)
def _count(conn:sqlite3.Connection,table:str)->int:
    exists=conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",(table,)).fetchone()
    return int(conn.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0]) if exists else 0

def run(database:Path,repo_root:Path,*,keep_backup:bool=True)->dict[str,Any]:
    database=database.resolve(); repo_root=repo_root.resolve()
    if not database.is_file(): raise FileNotFoundError(database)
    egg_path=repo_root/"egg.txt"; slist_path=repo_root/"2026-12-20#23-05-18.txt"
    if not egg_path.is_file() or not slist_path.is_file():
        raise FileNotFoundError("Required gameplay captures egg.txt and 2026-12-20#23-05-18.txt must both exist")
    stamp=datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    original_backup=database.with_name(database.name+f".pre-full-gameplay.{stamp}.bak")
    _backup(database,original_backup); db=None
    try:
        db=BotDatabase(database,require_existing=True,verify_integrity=True)
        egg_result=import_egg_knowledge(db,egg_path=egg_path,run_indexers=True)
        segment_dispositions=disposition_unparsed_segments(db)
        if segment_dispositions.get('status')!='PASS':
            raise RuntimeError(f"Unparsed help segment disposition incomplete: {segment_dispositions}")
        slist_result=import_slist_capture(db,slist_path)
        db.conn.commit()
        status_rows=db.conn.execute(
            "SELECT COALESCE(NULLIF(status,''),'unclassified'),COUNT(*) FROM hlist_manifest GROUP BY COALESCE(NULLIF(status,''),'unclassified')"
        ).fetchall()
        hlist_status_counts={str(row[0]):int(row[1]) for row in status_rows}
        counts={"help_topics":_count(db.conn,"help_topics"),"hlist_manifest":_count(db.conn,"hlist_manifest"),
          "help_entry_archive":_count(db.conn,"help_entry_archive"),"skills":_count(db.conn,"skills"),
          "skill_classes":int(db.conn.execute('SELECT COUNT(DISTINCT "class") FROM skills').fetchone()[0]),
          "slist_skill_source_evidence":_count(db.conn,"slist_skill_source_evidence"),
          "unparsed_segments_total":segment_dispositions["total"],
          "unparsed_segments_dispositioned":segment_dispositions["dispositioned"],
          "hlist_declared_total":int(egg_result.get("hlist_declared_total") or 0),
          "hlist_duplicate_entries":max(0,int(egg_result.get("hlist_declared_total") or 0)-_count(db.conn,"hlist_manifest")),
          "hlist_status_counts":hlist_status_counts,
          "hlist_dispositioned":sum(hlist_status_counts.values()),
          "hlist_unresolved_count":hlist_status_counts.get("pending",0)+hlist_status_counts.get("refused",0),
          "hlist_immortal_only_count":hlist_status_counts.get("immortal_only",0),
          "help_entries_parsed":int(egg_result.get("help_entries_parsed") or 0),
          "help_captured":int(egg_result.get("help_captured") or 0),
          "help_refused":int(egg_result.get("help_refused") or 0),
          "help_immortal_only":int(egg_result.get("help_immortal_only") or 0)}
        if counts["help_topics"]<800 or counts["hlist_manifest"]<800:
            raise RuntimeError(f"egg.txt help coverage incomplete: {counts}")
        if counts["hlist_dispositioned"]!=counts["hlist_manifest"] or counts["hlist_status_counts"].get("unclassified",0):
            raise RuntimeError(f"One or more HLIST entries lack an explicit disposition: {counts}")
        if counts["skills"]<1000 or counts["skill_classes"]<12:
            raise RuntimeError(f"SLIST class/skill coverage incomplete: {counts}")
        db.close(); db=None
        result=ingest_repository(database,repo_root,keep_backup=keep_backup)
        result["gameplay_catalogue_ingestion"]={"egg_import":egg_result,"slist_import":slist_result,"unparsed_segment_disposition":segment_dispositions,
          "verified_table_counts":counts,"status":"PASS",
          "evidence_class":"captured_historical_gameplay_reference_not_live_verified"}
        result["verification"]["gameplay_catalogue_counts"]=counts
        if not keep_backup: original_backup.unlink(missing_ok=True)
        else: result["original_pre_ingestion_backup"]=original_backup.name
        return result
    except Exception:
        if db is not None:
            try: db.close()
            except Exception: pass
        _restore(original_backup,database)
        raise

def main()->int:
    p=argparse.ArgumentParser(description=__doc__); p.add_argument("--database",required=True,type=Path)
    p.add_argument("--repo-root",default=str(ROOT),type=Path); p.add_argument("--remove-backup-on-success",action="store_true")
    a=p.parse_args(); result=run(a.database,a.repo_root,keep_backup=not a.remove_backup_on_success)
    print(json.dumps(result,indent=2,sort_keys=True)); return 0
if __name__=="__main__": raise SystemExit(main())
