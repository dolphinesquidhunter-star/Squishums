#!/usr/bin/env python3
"""Idempotent FTS index of every non-secret database row and Git-tracked repository file."""
from __future__ import annotations
import argparse, hashlib, io, json, mimetypes, re, sqlite3, subprocess, zipfile
from datetime import datetime, timezone
from pathlib import Path

VERSION = "1.1.0"
SECRET_COLUMNS = ("password","passwd","secret","token","credential","private_key",
                  "access_key","api_key","cookie","raw_b64","authorization_header")
SECRET_PATHS = ("secrets/","private_data/","private-data/","private_keys/","private-keys/")
SECRET_NAMES = {".env",".env.local",".env.production",".env.development",
                "dod_local_credentials.json","credentials.json","secrets.json",
                "id_rsa","id_dsa","id_ed25519","known_hosts"}
PRIVATE_KEY_SUFFIXES = {".pem",".p12",".pfx",".key",".jks",".keystore"}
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
    """Redact credential values from plain text, JSON, config, and log formats."""
    patterns = (
        # Unquoted key/value and shell assignment forms.
        r"(?i)(\b(?:password|passwd|passphrase|api[_ -]?key|access[_ -]?token|"
        r"refresh[_ -]?token|client[_ -]?secret|authorization)\b\s*[:=]\s*)([^\s,;]+)",
        # JSON/YAML quoted keys and quoted or unquoted scalar values.
        r"(?i)([\"']?(?:password|passwd|passphrase|api[_ -]?key|access[_ -]?token|"
        r"refresh[_ -]?token|client[_ -]?secret|authorization)[\"']?\s*:\s*[\"']?)([^\"',;\s}\]]+)",
        # HTTP bearer authorization: preserve the scheme, redact the actual token.
        r"(?i)(authorization\s*[:=]\s*Bearer\s+)([^\s,;]+)",
        # Common environment variable credential names.
        r"(?i)(\b(?:DOD_[A-Z0-9_]*(?:PASSWORD|TOKEN|SECRET|KEY)|"
        r"OPENAI_API_KEY|GOOGLE_API_KEY|GITHUB_TOKEN|GH_TOKEN)\s*=\s*)([^\s]+)",
    )
    for pattern in patterns:
        text = re.sub(pattern, r"\1[REDACTED]", text)
    text = re.sub(
        r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----",
        "[PRIVATE KEY REDACTED]",
        text,
        flags=re.DOTALL,
    )
    return text


def sensitive_path(path: str) -> bool:
    low = path.lower().replace("\\","/")
    name = Path(low).name
    if name in SECRET_NAMES or (name.startswith(".env.") and name not in SAFE_TEMPLATES):
        return True
    if any(p in low for p in SECRET_PATHS):
        return True
    if Path(name).suffix.lower() in PRIVATE_KEY_SUFFIXES:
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
      schema_sha256 TEXT NOT NULL,indexed_at_utc TEXT NOT NULL,index_version TEXT NOT NULL,
      binary_asset_values INTEGER NOT NULL DEFAULT 0);
    CREATE TABLE IF NOT EXISTS botbrain_knowledge_binary_assets(
      asset_id INTEGER PRIMARY KEY,source_table TEXT NOT NULL,source_key TEXT NOT NULL,
      source_column TEXT NOT NULL,content_sha256 TEXT NOT NULL,byte_size INTEGER NOT NULL,
      media_type TEXT NOT NULL,content BLOB NOT NULL,evidence_class TEXT NOT NULL,
      indexed_at_utc TEXT NOT NULL,UNIQUE(source_table,source_key,source_column));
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
    CREATE TABLE IF NOT EXISTS botbrain_repository_ref_state(
      ref_name TEXT PRIMARY KEY,git_commit TEXT NOT NULL,tracked_files INTEGER NOT NULL,
      indexed_text_files INTEGER NOT NULL,indexed_binary_files INTEGER NOT NULL,
      excluded_files INTEGER NOT NULL,text_chunks INTEGER NOT NULL,archive_entries INTEGER NOT NULL,
      indexed_at_utc TEXT NOT NULL);
    """)
    manifest_columns = {
        str(row[1]) for row in conn.execute(
            "PRAGMA table_info(botbrain_knowledge_index_manifest)"
        ).fetchall()
    }
    if "binary_asset_values" not in manifest_columns:
        conn.execute(
            "ALTER TABLE botbrain_knowledge_index_manifest "
            "ADD COLUMN binary_asset_values INTEGER NOT NULL DEFAULT 0"
        )

def detect_media_type(column: str, data: bytes) -> str:
    """Identify common binary media types without changing original bytes."""
    name = str(column or "").lower()
    if data.startswith(bytes.fromhex("89504e470d0a1a0a")):
        return "image/png"
    if data.startswith(bytes.fromhex("ffd8ff")):
        return "image/jpeg"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return "image/webp"
    if data.startswith(bytes.fromhex("504b0304")):
        return "application/zip"
    if data.lstrip().startswith((b"<svg", b"<?xml")):
        return "image/svg+xml"
    return "application/octet-stream"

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
    current_version = conn.execute(
        "SELECT MIN(index_version) FROM botbrain_knowledge_index_manifest"
    ).fetchone()[0]
    if not force and current_version == VERSION:
        return database_index_report(conn)
    conn.execute("DELETE FROM botbrain_knowledge_fts")
    conn.execute("DELETE FROM botbrain_knowledge_binary_assets")
    conn.execute("DELETE FROM botbrain_knowledge_index_manifest")
    tables=[r[0] for r in conn.execute(
      "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' "
      "AND name NOT LIKE 'botbrain_knowledge_%' AND name NOT LIKE 'botbrain_repository_%' "
      "AND name NOT LIKE 'squishums_search_fts%' ORDER BY name")]
    total=indexed_total=empty_total=binary_total=0
    manifests=[]
    for table in tables:
        info=conn.execute(f"PRAGMA table_info({quote_id(table)})").fetchall()
        cols=[str(r["name"]) for r in info]
        pk=[str(r["name"]) for r in sorted(info,key=lambda x:int(x["pk"] or 0)) if int(r["pk"] or 0)]
        keep=[c for c in cols if not any(secret in c.lower() for secret in SECRET_COLUMNS)]
        excluded=sorted(set(cols)-set(keep))
        schema_hash=digest(json.dumps([(r["name"],r["type"],r["pk"]) for r in info],sort_keys=True).encode())
        count=conn.execute(f"SELECT COUNT(*) FROM {quote_id(table)}").fetchone()[0]
        total+=count
        indexed=empty=scan=binary_values=0
        text_batch=[]
        binary_batch=[]
        if keep:
            order=" ORDER BY "+",".join(quote_id(c) for c in pk) if pk else ""
            cur=conn.execute(f"SELECT {','.join(quote_id(c) for c in keep)} FROM {quote_id(table)}{order}")
            while True:
                rows=cur.fetchmany(500)
                if not rows:
                    break
                for row in rows:
                    values=dict(row)
                    key="|".join(
                        f"{c}={values[c]}" for c in pk if values.get(c) is not None
                    )
                    if not key:
                        scan+=1
                        key=f"scan={scan}"
                    parts=[]
                    for col,val in values.items():
                        if val is None:
                            continue
                        if isinstance(val,(bytes,bytearray,memoryview)):
                            payload=bytes(val)
                            if payload:
                                binary_batch.append((
                                    table,key,col,digest(payload),len(payload),
                                    detect_media_type(col,payload),sqlite3.Binary(payload),
                                    evidence_class(table),now(),
                                ))
                                binary_values+=1
                            continue
                        value=redacted(str(val).strip())
                        if value:
                            parts.append(f"{col}: {value}")
                    if parts:
                        text_batch.append((table,key,evidence_class(table),"\\n".join(parts)))
                        indexed+=1
                    else:
                        empty+=1
                if len(text_batch)>=1000:
                    conn.executemany(
                        "INSERT INTO botbrain_knowledge_fts VALUES(?,?,?,?)",text_batch
                    )
                    text_batch=[]
                if len(binary_batch)>=100:
                    conn.executemany(
                        "INSERT OR REPLACE INTO botbrain_knowledge_binary_assets("
                        "source_table,source_key,source_column,content_sha256,byte_size,media_type,"
                        "content,evidence_class,indexed_at_utc) VALUES(?,?,?,?,?,?,?,?,?)",
                        binary_batch,
                    )
                    binary_batch=[]
            if text_batch:
                conn.executemany(
                    "INSERT INTO botbrain_knowledge_fts VALUES(?,?,?,?)",text_batch
                )
            if binary_batch:
                conn.executemany(
                    "INSERT OR REPLACE INTO botbrain_knowledge_binary_assets("
                    "source_table,source_key,source_column,content_sha256,byte_size,media_type,"
                    "content,evidence_class,indexed_at_utc) VALUES(?,?,?,?,?,?,?,?,?)",
                    binary_batch,
                )
        else:
            empty=count
        indexed_total+=indexed
        empty_total+=empty
        binary_total+=binary_values
        manifests.append((
            table,count,indexed,empty,json.dumps(excluded),schema_hash,now(),VERSION,binary_values
        ))
    conn.executemany(
        "INSERT INTO botbrain_knowledge_index_manifest VALUES(?,?,?,?,?,?,?,?,?)",manifests
    )
    conn.commit()
    return {
        "source_tables":len(tables),"source_rows":total,"indexed_rows":indexed_total,
        "empty_or_nontext_rows":empty_total,"binary_asset_values":binary_total,
        "excluded_sensitive_columns":sum(len(json.loads(r[4])) for r in manifests),
        "index_version":VERSION,
    }

def database_index_report(conn):
    a=conn.execute(
        "SELECT COUNT(*),COUNT(DISTINCT source_table) FROM botbrain_knowledge_fts"
    ).fetchone()
    b=conn.execute(
        "SELECT COUNT(*),COALESCE(SUM(source_rows),0),COALESCE(SUM(indexed_rows),0),"
        "COALESCE(SUM(empty_or_nontext_rows),0),COALESCE(SUM(binary_asset_values),0) "
        "FROM botbrain_knowledge_index_manifest"
    ).fetchone()
    return {
        "indexed_rows":a[0],"indexed_tables":a[1],"manifest_tables":b[0],
        "source_rows":b[1],"indexed_source_rows":b[2],
        "empty_or_nontext_rows":b[3],"binary_asset_values":b[4],
        "binary_asset_blobs":conn.execute(
            "SELECT COUNT(*) FROM botbrain_knowledge_binary_assets"
        ).fetchone()[0],
        "index_version":VERSION,
    }

def git(root,*args):
    return subprocess.run(["git",*args],cwd=root,check=True,stdout=subprocess.PIPE).stdout.decode("utf-8","replace").strip()

def add_repo_chunk(conn,path,category,member,n,start,end,content):
    h=digest(content.encode("utf-8","replace"))
    conn.execute("INSERT OR REPLACE INTO botbrain_repository_chunks(source_path,archive_entry,chunk_no,"
                 "line_start,line_end,content_sha256,content) VALUES(?,?,?,?,?,?,?)",
                 (path,member,n,start,end,h,content))
    conn.execute("INSERT INTO botbrain_repository_fts VALUES(?,?,?,?,?,?)",
                 (path,category,member or "",str(start),str(end),content))

def index_archive_members(conn, container_path, archive_bytes, git_commit,
                         container_git_blob_sha, timestamp, *, depth=0, member_prefix=""):
    """Index every non-directory archive member, retaining exact bytes or explicit exclusion.

    Nested archives are recursively inspected. Each member gets its own source-manifest row;
    text is FTS-indexed with line provenance, while binary images/maps are stored byte-exact
    and get searchable metadata descriptors. Sensitive entries are recorded as excluded
    without reading or persisting their content.
    """
    stats = {"entries": 0, "text_chunks": 0, "binary_assets": 0,
             "excluded_entries": 0, "nested_archives": 0}
    if depth > 4 or not zipfile.is_zipfile(io.BytesIO(archive_bytes)):
        return stats
    try:
        with zipfile.ZipFile(io.BytesIO(archive_bytes)) as archive:
            for info in archive.infolist():
                if info.is_dir():
                    continue
                entry_name = f"{member_prefix}{info.filename}"
                member_source = f"{container_path}!{entry_name}"
                stats["entries"] += 1
                if sensitive_path(info.filename):
                    marker_hash = digest(
                        f"EXCLUDED:{member_source}:{info.file_size}".encode("utf-8")
                    )
                    mime = mimetypes.guess_type(info.filename)[0] or "application/octet-stream"
                    conn.execute(
                        "INSERT OR REPLACE INTO botbrain_repository_files(source_path,git_commit,git_blob_sha,"
                        "content_sha256,byte_size,mime_type,category,disposition,disposition_reason,line_count,"
                        "indexed_chunks,blob_sha256,indexed_at_utc) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (member_source, git_commit, container_git_blob_sha, marker_hash,
                         int(info.file_size), mime, "excluded_sensitive", "excluded",
                         "credential/private-key archive member; raw bytes not read or stored",
                         None, 0, None, timestamp),
                    )
                    stats["excluded_entries"] += 1
                    continue
                try:
                    member_bytes = archive.read(info)
                except Exception as exc:
                    raise RuntimeError(f"Unable to read archive member {member_source}: {exc}") from exc
                if len(member_bytes) != int(info.file_size):
                    raise RuntimeError(
                        f"Archive member size mismatch for {member_source}: "
                        f"expected {info.file_size}, got {len(member_bytes)}"
                    )
                member_hash = digest(member_bytes)
                mime = mimetypes.guess_type(info.filename)[0] or "application/octet-stream"
                conn.execute(
                    "INSERT OR IGNORE INTO botbrain_repository_blobs VALUES(?,?,?,?,?)",
                    (member_hash, len(member_bytes), sqlite3.Binary(member_bytes), mime, member_source),
                )
                category, disposition, reason = classify(info.filename)
                line_count = None
                chunk_count = 0
                if disposition == "indexed_text":
                    try:
                        member_text = member_bytes.decode("utf-8-sig")
                    except UnicodeDecodeError:
                        member_text = member_bytes.decode("latin-1")
                    member_text = redacted(member_text)
                    line_count = len(member_text.splitlines())
                    for number, (start, end, chunk) in enumerate(chunks(member_text), 1):
                        add_repo_chunk(
                            conn, container_path, "archive_member_reference",
                            entry_name, number, start, end, chunk,
                        )
                        chunk_count += 1
                        stats["text_chunks"] += 1
                else:
                    descriptor = (
                        f"Archive asset: {member_source}\nCategory: {category}\nMIME: {mime}\n"
                        f"Bytes: {len(member_bytes)}\nSHA256: {member_hash}\n"
                        f"Container Git commit: {git_commit}\nContainer Git blob: {container_git_blob_sha}"
                    )
                    add_repo_chunk(
                        conn, container_path, "archive_member_asset",
                        entry_name, 1, 0, 0, descriptor,
                    )
                    chunk_count = 1
                    stats["binary_assets"] += 1
                conn.execute(
                    "INSERT OR REPLACE INTO botbrain_repository_files(source_path,git_commit,git_blob_sha,"
                    "content_sha256,byte_size,mime_type,category,disposition,disposition_reason,line_count,"
                    "indexed_chunks,blob_sha256,indexed_at_utc) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (member_source, git_commit, container_git_blob_sha, member_hash,
                     len(member_bytes), mime, category, disposition,
                     reason + "; member of " + container_path, line_count,
                     chunk_count, member_hash, timestamp),
                )
                if zipfile.is_zipfile(io.BytesIO(member_bytes)):
                    nested = index_archive_members(
                        conn, container_path, member_bytes, git_commit,
                        container_git_blob_sha, timestamp, depth=depth + 1,
                        member_prefix=entry_name + "!",
                    )
                    stats["entries"] += nested["entries"]
                    stats["text_chunks"] += nested["text_chunks"]
                    stats["binary_assets"] += nested["binary_assets"]
                    stats["excluded_entries"] += nested["excluded_entries"]
                    stats["nested_archives"] += nested["nested_archives"] + 1
    except (OSError, zipfile.BadZipFile) as exc:
        raise RuntimeError(f"Invalid repository archive {container_path}: {exc}") from exc
    return stats


def ingest_repository(conn,repo_root):
    root=Path(repo_root).resolve(); commit=git(root,"rev-parse","HEAD")
    raw=subprocess.run(["git","ls-files","-z"],cwd=root,check=True,stdout=subprocess.PIPE).stdout
    paths=[x.decode("utf-8","surrogateescape") for x in raw.split(b"\0") if x]
    if not paths: raise RuntimeError(f"No tracked source files in {root}")
    for table in ("botbrain_repository_fts","botbrain_repository_chunks","botbrain_repository_files","botbrain_repository_index_state","botbrain_repository_ref_state"):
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
            if zipfile.is_zipfile(io.BytesIO(data)):
                archive_stats = index_archive_members(
                    conn, rel, data, commit, blob_sha, timestamp
                )
                n += archive_stats["text_chunks"] + archive_stats["binary_assets"]
                nc += archive_stats["text_chunks"] + archive_stats["binary_assets"]
                na += archive_stats["entries"]
        conn.execute("INSERT OR REPLACE INTO botbrain_repository_files(source_path,git_commit,git_blob_sha,"
                     "content_sha256,byte_size,mime_type,category,disposition,disposition_reason,line_count,"
                     "indexed_chunks,blob_sha256,indexed_at_utc) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                     (rel,commit,blob_sha,h,size,mime,category,disposition,reason,line_count,n,
                      h if disposition!="excluded" else None,timestamp))
        if (nt+nb+ne)%25==0: conn.commit()
    conn.execute("INSERT INTO botbrain_repository_index_state VALUES(1,?,?,?,?,?,?,?, ?,?)",
                 (commit,len(paths),nt,nb,ne,nc,na,timestamp,VERSION))
    current_ref = git(root, "branch", "--show-current") or "HEAD"
    conn.execute(
        "INSERT OR REPLACE INTO botbrain_repository_ref_state VALUES(?,?,?,?,?,?,?,?,?)",
        (current_ref, commit, len(paths), nt, nb, ne, nc, na, timestamp),
    )
    conn.commit()
    return {"git_commit":commit,"tracked_files":len(paths),"indexed_text_files":nt,
            "indexed_binary_files":nb,"excluded_files":ne,"text_chunks":nc,
            "archive_text_entries":na,"unaccounted_files":0,"index_version":VERSION}


def _cat_file_blobs(root: Path, blob_shas: list[str]):
    """Read unique Git blobs in one batch request without pipe deadlocks."""
    if not blob_shas:
        return
    payload = "".join(sha + "\n" for sha in blob_shas).encode("ascii")
    proc = subprocess.run(
        ["git", "cat-file", "--batch"], cwd=root, input=payload,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True,
    )
    output = proc.stdout
    pos = 0
    for expected in blob_shas:
        end = output.find(b"\n", pos)
        if end < 0:
            raise RuntimeError(f"Missing Git blob header for {expected}")
        header = output[pos:end].decode("ascii", "replace").split()
        pos = end + 1
        if len(header) < 3 or header[1] != "blob":
            raise RuntimeError(f"Git blob unavailable for {expected}: {header}")
        size = int(header[2])
        data = output[pos:pos + size]
        if len(data) != size:
            raise RuntimeError(f"Truncated Git blob {expected}: expected {size}, got {len(data)}")
        pos += size
        if output[pos:pos + 1] != b"\n":
            raise RuntimeError(f"Malformed git cat-file batch separator for {expected}")
        pos += 1
        yield expected, data


def ingest_repository_refs(conn, repo_root, *, refs=None, include_all_branches=False):
    """Index additional Git refs without checking them out or overwriting the active tree.

    Every source variant is namespaced under @gitref/<ref>/<path>, and retains the
    immutable commit/blob IDs. This closes the gap where relevant capture documents or
    assets exist only on an open feature, Knowledge, Audit, or historical branch.
    """
    root = Path(repo_root).resolve()
    candidates = list(refs or [])
    if include_all_branches:
        raw = subprocess.run(
            ["git", "for-each-ref", "--format=%(refname:short)", "refs/heads", "refs/remotes/origin"],
            cwd=root, check=True, stdout=subprocess.PIPE,
        ).stdout.decode("utf-8", "replace").splitlines()
        candidates.extend(raw)
    current_commit = git(root, "rev-parse", "HEAD")
    current_name = git(root, "branch", "--show-current") or "HEAD"
    seen_names: set[str] = set()
    seen_commits: set[str] = {current_commit}
    timestamp = now()
    totals = {"refs": 0, "tracked_files": 0, "indexed_text_files": 0,
              "indexed_binary_files": 0, "excluded_files": 0,
              "text_chunks": 0, "archive_text_entries": 0}
    for ref_name in candidates:
        name = str(ref_name).strip()
        if not name or name in seen_names:
            continue
        seen_names.add(name)
        try:
            commit = git(root, "rev-parse", name + "^{commit}")
        except (subprocess.CalledProcessError, UnicodeDecodeError):
            continue
        # Index each named ref under its own @gitref/<ref>/ prefix even when
        # multiple refs share a commit. Content blobs remain deduplicated by SHA,
        # but branch-specific manifests and retrieval provenance stay complete.
        seen_commits.add(commit)
        raw_tree = subprocess.run(
            ["git", "ls-tree", "-r", "-z", "--full-tree", commit],
            cwd=root, check=True, stdout=subprocess.PIPE,
        ).stdout
        entries = []
        for entry in raw_tree.split(b"\0"):
            if not entry:
                continue
            try:
                meta, raw_path = entry.split(b"\t", 1)
                mode, obj_type, blob_sha = meta.decode("ascii").split(" ", 2)
                if obj_type != "blob":
                    continue
                rel = raw_path.decode("utf-8", "surrogateescape")
                entries.append((rel, mode, blob_sha))
            except (ValueError, UnicodeDecodeError):
                continue
        blob_ids = list(dict.fromkeys(blob for _, _, blob in entries))
        blob_cache = dict(_cat_file_blobs(root, blob_ids))
        counts = {"tracked_files": len(entries), "indexed_text_files": 0,
                  "indexed_binary_files": 0, "excluded_files": 0,
                  "text_chunks": 0, "archive_text_entries": 0}
        for rel, mode, blob_sha in entries:
            source_path = f"@gitref/{name}/{rel}"
            category, disposition, reason = classify(rel)
            data = blob_cache[blob_sha]
            content_hash = digest(data)
            size = len(data)
            mime = mimetypes.guess_type(rel)[0] or "application/octet-stream"
            line_count = None
            chunk_count = 0
            if disposition == "excluded":
                counts["excluded_files"] += 1
            else:
                conn.execute(
                    "INSERT OR IGNORE INTO botbrain_repository_blobs VALUES(?,?,?,?,?)",
                    (content_hash, size, sqlite3.Binary(data), mime, source_path),
                )
                if disposition == "indexed_text":
                    try:
                        decoded = data.decode("utf-8-sig")
                    except UnicodeDecodeError:
                        decoded = data.decode("latin-1")
                    decoded = redacted(decoded)
                    line_count = len(decoded.splitlines())
                    for number, (start, end, chunk) in enumerate(chunks(decoded), 1):
                        add_repo_chunk(conn, source_path, category, None, number, start, end, chunk)
                        chunk_count += 1
                        counts["text_chunks"] += 1
                    counts["indexed_text_files"] += 1
                else:
                    marker = (
                        f"Repository asset: {source_path}\nCategory: {category}\nMIME: {mime}\n"
                        f"Bytes: {size}\nSHA256: {content_hash}\nGit commit: {commit}\nGit blob: {blob_sha}"
                    )
                    add_repo_chunk(conn, source_path, category, None, 1, 0, 0, marker)
                    chunk_count = 1
                    counts["indexed_binary_files"] += 1
                if zipfile.is_zipfile(io.BytesIO(data)):
                    archive_stats = index_archive_members(
                        conn, source_path, data, commit, blob_sha, timestamp
                    )
                    archive_chunks = archive_stats["text_chunks"] + archive_stats["binary_assets"]
                    chunk_count += archive_chunks
                    counts["text_chunks"] += archive_chunks
                    counts["archive_text_entries"] += archive_stats["entries"]
            conn.execute(
                "INSERT OR REPLACE INTO botbrain_repository_files(source_path,git_commit,git_blob_sha,"
                "content_sha256,byte_size,mime_type,category,disposition,disposition_reason,line_count,"
                "indexed_chunks,blob_sha256,indexed_at_utc) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (source_path, commit, blob_sha, content_hash, size, mime, category, disposition,
                 reason, line_count, chunk_count, content_hash if disposition != "excluded" else None, timestamp),
            )
            if counts["tracked_files"] and sum(counts.values()) % 100 == 0:
                conn.commit()
        conn.execute(
            "INSERT OR REPLACE INTO botbrain_repository_ref_state VALUES(?,?,?,?,?,?,?,?,?)",
            (name, commit, counts["tracked_files"], counts["indexed_text_files"],
             counts["indexed_binary_files"], counts["excluded_files"], counts["text_chunks"],
             counts["archive_text_entries"], timestamp),
        )
        conn.commit()
        totals["refs"] += 1
        for key in counts:
            totals[key] += counts[key]
    conn.commit()
    return totals


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--database",required=True); p.add_argument("--repo-root",default=".")
    p.add_argument("--database-only",action="store_true"); p.add_argument("--force",action="store_true")
    p.add_argument("--integrity-check",action="store_true")
    p.add_argument("--include-all-branches",action="store_true",
                   help="Also index every distinct local/remote Git branch with per-ref provenance")
    p.add_argument("--extra-ref",action="append",default=[],
                   help="Additional Git branch/tag/commit ref to index (repeatable)")
    a=p.parse_args()
    db=Path(a.database).expanduser().resolve()
    if not db.is_file(): p.error(f"Database does not exist: {db}")
    conn=sqlite3.connect(str(db),timeout=60); conn.execute("PRAGMA journal_mode=WAL")
    try:
        print("DATABASE_INDEX="+json.dumps(build_database_index(conn,a.force),sort_keys=True))
        if not a.database_only:
            print("REPOSITORY_INDEX="+json.dumps(ingest_repository(conn,a.repo_root),sort_keys=True))
            if a.include_all_branches or a.extra_ref:
                print("REPOSITORY_REF_INDEX="+json.dumps(
                    ingest_repository_refs(conn,a.repo_root,refs=a.extra_ref,
                                           include_all_branches=a.include_all_branches),sort_keys=True))
        if a.integrity_check:
            check=conn.execute("PRAGMA integrity_check").fetchone()[0]
            fk=len(conn.execute("PRAGMA foreign_key_check").fetchall())
            print("INTEGRITY_CHECK="+str(check)); print("FOREIGN_KEY_VIOLATIONS="+str(fk))
            if check!="ok" or fk: return 2
        return 0
    finally: conn.close()

if __name__=="__main__":
    raise SystemExit(main())
