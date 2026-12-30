#!/usr/bin/env python3
"""Idempotent FTS index of every non-secret database row and Git-tracked repository file."""
from __future__ import annotations
import argparse, hashlib, json, mimetypes, re, sqlite3, subprocess, zipfile
from datetime import datetime, timezone
from pathlib import Path

VERSION = "1.0.0"
SECRET_COLUMNS = ("password","passwd","secret","token","credential","private_key",
                  "access_key","api_key","cookie","raw_b64","authorization_header")
SECRET_PATHS = ("secrets/","private_data/","private-data/")
SECRET_NAMES = {".env",".env.local",".env.production",".env.development",
                "dod_local_credentials.json","credentials.json","secrets.json"}
SAFE_TEMPLATES = {".env.example",".env.template",".env.sample"}
TEXT_EXTS = {".txt",".md",".rst",".py",".pyi",".js",".jsx",".ts",".tsx",".json",".jsonl",
             ".yaml",".yml",".toml",".ini",".cfg",".conf",".xml",".html",".htm",".css",
             ".scss",".sql",".sh",".bat",".ps1",".lua",".csv",".tsv",".log",".properties",
             ".example",".dot",".svg"}
IMAGE_EXTS = {".png",".jpg",".jpeg",".gif",".webp",".bmp",".ico"}

def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00","Z")

def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()

def quote_id(name: str) -> str:
    return '"' + name.replace('"','""') + '"'

def redacted(text: str) -> str:
    pats = (
      r"(?i)(\b(?:password|passwd|passphrase|api[_ -]?key|access[_ -]?token|refresh[_ -]?token|authorization)\b\s*[:=]\s*)([^\s,;]+)",
      r"(?i)(\b(?:DOD_[A-Z0-9_]*(?:PASSWORD|TOKEN|SECRET|KEY)|OPENAI_API_KEY|GOOGLE_API_KEY)\s*=\s*)([^\s]+)",
    )
    for pattern in pats:
        text = re.sub(pattern, r"\1[REDACTED]", text)
    return text

def sensitive_path(path: str) -> bool:
    low = path.lower().replace("\\","/")
    name = Path(low).name
    if name in SECRET_NAMES or (name.startswith(".env.") and name not in SAFE_TEMPLATES):
        return True
    if any(p in low for p in SECRET_PATHS):
        return True
    if "credential" in name and not name.endswith((".example",".example.json",".template",".template.json")):
        return True
    return False

def classify(path: str):
    low = path.lower().replace("\\","/")
    name, ext = Path(low).name, Path(low).suffix
    if sensitive_path(low):
        return "excluded_sensitive","excluded","credential or private-data path"
    if ext in IMAGE_EXTS:
        return "gameplay_visual_or_map_asset","indexed_binary_asset","exact bytes retained; metadata searchable"
    if ext == ".zip":
        return "source_archive","indexed_archive_and_blob","archive bytes and member bytes retained; text members indexed"
    if ext in {".dot",".svg"}:
        return "gameplay_map_text_asset","indexed_text","exact source bytes retained; map text indexed"
    if ext in TEXT_EXTS or not ext:
        if any(x in low for x in ("tests/","test_",".test.",".spec.")):
            return "engineering_test","indexed_text","test source; not an authoritative gameplay fact"
        if any(x in low for x in ("dod_bot_pkg/","scripts/","src/","server","mudlet/",".github/")):
            return "engineering_source","indexed_text","implementation evidence; not a gameplay rule"
        if any(x in low for x in ("project_knowledge/","docs/","readme","game_mechanics","areas.txt","egg.txt","kzi.txt","gpt","ll.txt","2026-12-20")):
            return "gameplay_reference_or_project_document","indexed_text","reference/document; claims retain source status"
        if low.startswith("knowledge/"):
            return "captured_gameplay_knowledge","indexed_text","captured source; retain unresolved/conflict status"
        return "repository_text","indexed_text","tracked text retained with path and line provenance"
    return "repository_binary","indexed_binary_asset","exact bytes retained; metadata searchable"

def chunks(text: str, size: int=7000):
    lines=text.splitlines()
    if not lines:
        if text: yield 1,1,text
        return
    start=1; buf=[]; length=0
    for n,line in enumerate(lines,1):
        if buf and length+len(line)+1>size:
            yield start,n-1,"\n".join(buf); buf=[]; length=0; start=n
        buf.append(line); length+=len(line)+1
    if buf: yield start,len(lines),"\n".join(buf)

def create_schema(conn):
    conn.executescript("""
    CREATE TABLE IF NOT EXISTS botbrain_knowledge_index_manifest(
      source_table TEXT PRIMARY KEY,source_rows INTEGER NOT NULL,indexed_rows INTEGER NOT NULL,
      empty_or_nontext_rows INTEGER NOT NULL,excluded_columns_json TEXT NOT NULL,
      schema_sha256 TEXT NOT NULL,indexed_at_utc TEXT NOT NULL,index_version TEXT NOT NULL);
    CREATE VIRTUAL TABLE IF NOT EXISTS botbrain_knowledge_fts USING fts5(
      source_table UNINDEXED,source_key UNINDEXED,evidence_class UNINDEXED,content,
      tokenize='unicode61 remove_diacritics 2');
    CREATE TABLE IF NOT EXISTS botbrain_repository_files(
      source_path TEXT PRIMARY KEY,git_commit TEXT,git_blob_sha TEXT,content_sha256 TEXT NOT NULL,
      byte_size INTEGER NOT NULL,mime_type TEXT,category TEXT NOT NULL,disposition TEXT NOT NULL,
      disposition_reason TEXT NOT NULL,line_count INTEGER,indexed_chunks INTEGER NOT NULL DEFAULT 0,
      blob_sha256 TEXT,indexed_at_utc TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS botbrain_repository_blobs(
      content_sha256 TEXT PRIMARY KEY,byte_size INTEGER NOT NULL,content BLOB NOT NULL,
      media_type TEXT,first_source_path TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS botbrain_repository_chunks(
      chunk_id INTEGER PRIMARY KEY,source_path TEXT NOT NULL,archive_entry TEXT,chunk_no INTEGER NOT NULL,
      line_start INTEGER,line_end INTEGER,content_sha256 TEXT NOT NULL,content TEXT NOT NULL,
      UNIQUE(source_path,archive_entry,chunk_no));
    CREATE VIRTUAL TABLE IF NOT EXISTS botbrain_repository_fts USING fts5(
      source_path UNINDEXED,category UNINDEXED,archive_entry UNINDEXED,
      line_start UNINDEXED,line_end UNINDEXED,content,
      tokenize='unicode61 remove_diacritics 2');
    CREATE TABLE IF NOT EXISTS botbrain_repository_index_state(
      singleton INTEGER PRIMARY KEY CHECK(singleton=1),git_commit TEXT,tracked_files INTEGER NOT NULL,
      indexed_text_files INTEGER NOT NULL,indexed_binary_files INTEGER NOT NULL,
      excluded_files INTEGER NOT NULL,text_chunks INTEGER NOT NULL,archive_entries INTEGER NOT NULL,
      indexed_at_utc TEXT NOT NULL,index_version TEXT NOT NULL);
    """)

def evidence_class(table: str) -> str:
    t=table.lower()
    if any(x in t for x in ("claim","knowledge","help","quest","skill","mob","room","area",
                            "exit","item","shop","trainer","spawn","drop","map","cartobot")):
        return "gameplay_knowledge_candidate"
    if any(x in t for x in ("log","capture","encounter","death","kill","combat","trace","event",
                            "supervisor","unknown")):
        return "gameplay_observation_historical"
    if any(x in t for x in ("config","profile","credential","user","session")):
        return "configuration_or_identity"
    return "operational_database_record"

def build_database_index(conn, force=False):
    create_schema(conn)
    conn.row_factory=sqlite3.Row
    if not force and conn.execute("SELECT COUNT(*) FROM botbrain_knowledge_index_manifest").fetchone()[0]:
        return database_index_report(conn)
    conn.execute("DELETE FROM botbrain_knowledge_fts")
    conn.execute("DELETE FROM botbrain_knowledge_index_manifest")
    tables=[r[0] for r in conn.execute(
      "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' "
      "AND name NOT LIKE 'botbrain_knowledge_%' AND name NOT LIKE 'botbrain_repository_%' ORDER BY name")]
    total=indexed_total=empty_total=0; manifests=[]
    for table in tables:
        info=conn.execute(f"PRAGMA table_info({quote_id(table)})").fetchall()
        cols=[str(r["name"]) for r in info]
        pk=[str(r["name"]) for r in sorted(info,key=lambda x:int(x["pk"] or 0)) if int(r["pk"] or 0)]
        keep=[c for c in cols if not any(secret in c.lower() for secret in SECRET_COLUMNS)]
        excluded=sorted(set(cols)-set(keep))
        schema_hash=digest(json.dumps([(r["name"],r["type"],r["pk"]) for r in info],sort_keys=True).encode())
        count=conn.execute(f"SELECT COUNT(*) FROM {quote_id(table)}").fetchone()[0]
        total+=count; indexed=empty=scan=0; batch=[]
        if keep:
            order=" ORDER BY "+",".join(quote_id(c) for c in pk) if pk else ""
            cur=conn.execute(f"SELECT {','.join(quote_id(c) for c in keep)} FROM {quote_id(table)}{order}")
            while True:
                rows=cur.fetchmany(500)
                if not rows: break
                for row in rows:
                    values=dict(row); parts=[]
                    for col,val in values.items():
                        if val is None or isinstance(val,(bytes,bytearray,memoryview)): continue
                        value=redacted(str(val).strip())
                        if value: parts.append(f"{col}: {value}")
                    if not parts: empty+=1; continue
                    key="|".join(f"{c}={values[c]}" for c in pk if values.get(c) is not None)
                    if not key: scan+=1; key=f"scan={scan}"
                    batch.append((table,key,evidence_class(table),"\n".join(parts))); indexed+=1
                if len(batch)>=1000:
                    conn.executemany("INSERT INTO botbrain_knowledge_fts VALUES(?,?,?,?)",batch); batch=[]
            if batch: conn.executemany("INSERT INTO botbrain_knowledge_fts VALUES(?,?,?,?)",batch)
        else: empty=count
        indexed_total+=indexed; empty_total+=empty
        manifests.append((table,count,indexed,empty,json.dumps(excluded),schema_hash,now(),VERSION))
    conn.executemany("INSERT INTO botbrain_knowledge_index_manifest VALUES(?,?,?,?,?,?,?,?)",manifests)
    conn.commit()
    return {"source_tables":len(tables),"source_rows":total,"indexed_rows":indexed_total,
            "empty_or_nontext_rows":empty_total,"excluded_sensitive_columns":sum(len(json.loads(r[4])) for r in manifests),
            "index_version":VERSION}

def database_index_report(conn):
    a=conn.execute("SELECT COUNT(*),COUNT(DISTINCT source_table) FROM botbrain_knowledge_fts").fetchone()
    b=conn.execute("SELECT COUNT(*),COALESCE(SUM(source_rows),0),COALESCE(SUM(indexed_rows),0),"
                   "COALESCE(SUM(empty_or_nontext_rows),0) FROM botbrain_knowledge_index_manifest").fetchone()
    return {"indexed_rows":a[0],"indexed_tables":a[1],"manifest_tables":b[0],"source_rows":b[1],
            "indexed_source_rows":b[2],"empty_or_nontext_rows":b[3],"index_version":VERSION}

def git(root,*args):
    return subprocess.run(["git",*args],cwd=root,check=True,stdout=subprocess.PIPE).stdout.decode("utf-8","replace").strip()

def add_repo_chunk(conn,path,category,member,n,start,end,content):
    h=digest(content.encode("utf-8","replace"))
    conn.execute("INSERT OR REPLACE INTO botbrain_repository_chunks(source_path,archive_entry,chunk_no,"
                 "line_start,line_end,content_sha256,content) VALUES(?,?,?,?,?,?,?)",
                 (path,member,n,start,end,h,content))
    conn.execute("INSERT INTO botbrain_repository_fts VALUES(?,?,?,?,?,?)",
                 (path,category,member or "",str(start),str(end),content))

def ingest_repository(conn,repo_root):
    root=Path(repo_root).resolve(); commit=git(root,"rev-parse","HEAD")
    raw=subprocess.run(["git","ls-files","-z"],cwd=root,check=True,stdout=subprocess.PIPE).stdout
    paths=[x.decode("utf-8","surrogateescape") for x in raw.split(b"\0") if x]
    if not paths: raise RuntimeError(f"No tracked source files in {root}")
    for table in ("botbrain_repository_fts","botbrain_repository_chunks","botbrain_repository_files","botbrain_repository_index_state"):
        conn.execute(f"DELETE FROM {table}")
    nt=nb=ne=nc=na=0; timestamp=now()
    for rel in paths:
        category,disposition,reason=classify(rel); path=root/rel
        if disposition=="excluded":
            data=b""; h=digest(data); size=0; mime=mimetypes.guess_type(rel)[0]
            blob_sha=None; line_count=None; n=0; ne+=1
        else:
            data=path.read_bytes(); h=digest(data); size=len(data)
            mime=mimetypes.guess_type(rel)[0] or "application/octet-stream"
            blob_sha=git(root,"rev-parse",f"{commit}:{rel}")
            conn.execute("INSERT OR IGNORE INTO botbrain_repository_blobs VALUES(?,?,?,?,?)",
                         (h,size,sqlite3.Binary(data),mime,rel))
            line_count=None; n=0
            if disposition=="indexed_text":
                try: text=data.decode("utf-8-sig")
                except UnicodeDecodeError: text=data.decode("latin-1")
                text=redacted(text); line_count=len(text.splitlines())
                for no,(a,b,chunk) in enumerate(chunks(text),1):
                    add_repo_chunk(conn,rel,category,None,no,a,b,chunk); n+=1; nc+=1
                nt+=1
            else:
                marker=f"Repository asset: {rel}\nCategory: {category}\nMIME: {mime}\nBytes: {size}\nSHA256: {h}\nGit blob: {blob_sha}"
                add_repo_chunk(conn,rel,category,None,1,0,0,marker); n=1; nb+=1
            if zipfile.is_zipfile(path):
                try:
                    with zipfile.ZipFile(path) as zf:
                        for info in zf.infolist():
                            if info.is_dir() or info.file_size>20*1024*1024 or sensitive_path(info.filename): continue
                            try: member_bytes=zf.read(info)
                            except Exception: continue
                            member_path=f"{rel}!{info.filename}"
                            member_hash=digest(member_bytes)
                            member_mime=mimetypes.guess_type(info.filename)[0] or "application/octet-stream"
                            conn.execute("INSERT OR IGNORE INTO botbrain_repository_blobs VALUES(?,?,?,?,?)",
                                         (member_hash,len(member_bytes),sqlite3.Binary(member_bytes),member_mime,member_path))
                            ext=Path(info.filename).suffix.lower()
                            if ext in TEXT_EXTS or not ext:
                                try: member_text=member_bytes.decode("utf-8-sig")
                                except UnicodeDecodeError: member_text=member_bytes.decode("latin-1")
                                member_text=redacted(member_text)
                                for no,(a,b,chunk) in enumerate(chunks(member_text),1):
                                    add_repo_chunk(conn,rel,"archive_member_reference",info.filename,no,a,b,chunk)
                                    n+=1; nc+=1
                                na+=1
            conn.execute("INSERT INTO botbrain_repository_files VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                         (rel+"!"+info.filename if False else rel,commit,blob_sha,h,size,mime,category,disposition,
                          reason,line_count,n,h,timestamp,VERSION)) if False else None
        conn.execute("INSERT OR REPLACE INTO botbrain_repository_files(source_path,git_commit,git_blob_sha,"
                     "content_sha256,byte_size,mime_type,category,disposition,disposition_reason,line_count,"
                     "indexed_chunks,blob_sha256,indexed_at_utc) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                     (rel,commit,blob_sha,h,size,mime,category,disposition,reason,line_count,n,
                      h if disposition!="excluded" else None,timestamp))
        if (nt+nb+ne)%25==0: conn.commit()
    conn.execute("INSERT INTO botbrain_repository_index_state VALUES(1,?,?,?,?,?,?,?, ?,?)",
                 (commit,len(paths),nt,nb,ne,nc,na,timestamp,VERSION))
    conn.commit()
    return {"git_commit":commit,"tracked_files":len(paths),"indexed_text_files":nt,
            "indexed_binary_files":nb,"excluded_files":ne,"text_chunks":nc,
            "archive_text_entries":na,"unaccounted_files":0,"index_version":VERSION}

def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--database",required=True); p.add_argument("--repo-root",default=".")
    p.add_argument("--database-only",action="store_true"); p.add_argument("--force",action="store_true")
    p.add_argument("--integrity-check",action="store_true"); a=p.parse_args()
    db=Path(a.database).expanduser().resolve()
    if not db.is_file(): p.error(f"Database does not exist: {db}")
    conn=sqlite3.connect(str(db),timeout=60); conn.execute("PRAGMA journal_mode=WAL")
    try:
        print("DATABASE_INDEX="+json.dumps(build_database_index(conn,a.force),sort_keys=True))
        if not a.database_only:
            print("REPOSITORY_INDEX="+json.dumps(ingest_repository(conn,a.repo_root),sort_keys=True))
        if a.integrity_check:
            check=conn.execute("PRAGMA integrity_check").fetchone()[0]
            fk=len(conn.execute("PRAGMA foreign_key_check").fetchall())
            print("INTEGRITY_CHECK="+str(check)); print("FOREIGN_KEY_VIOLATIONS="+str(fk))
            if check!="ok" or fk: return 2
        return 0
    finally: conn.close()

if __name__=="__main__":
    raise SystemExit(main())
