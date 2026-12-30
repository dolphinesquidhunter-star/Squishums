"""Import historical SLIST class catalogues with exact source-line provenance."""
from __future__ import annotations
import hashlib, re
from datetime import datetime
from pathlib import Path
from typing import Any

ANSI_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
COMMAND_RE = re.compile(r"^\s*slist\s+([a-z][a-z0-9 _-]*)\s*$", re.I)
START_RE = re.compile(r"^\s*(Spell|Skill|Weapon|Tongue|Trap)\s+(\d+):\s*(.*?)\s*$", re.I)
COMPLETE_RE = re.compile(r"^(.*?)\s+\((\d+)\s*%\s*\)\s*$")
PROMPT_RE = re.compile(r"^\s*(?:<\d+/\d+\s|\[BOT\||\[DoD-Bot\])", re.I)
ALIASES = {"psioncist": "psionicist"}

def parse_slist_capture(text: str) -> dict[str, Any]:
    """Parse each captured slist class section; rejoin wrapped terminal lines."""
    entries=[]; commands=[]; current_class=None; pending=None
    def flush():
        nonlocal pending
        if pending is None: return
        match=COMPLETE_RE.match(pending["partial"])
        if match:
            name=re.sub(r"\s+"," ",match.group(1)).strip()
            if name:
                entries.append({"class_name":pending["class_name"],"type":pending["type"],
                    "level":pending["level"],"name":name.lower(),"adept_pct":int(match.group(2)),
                    "line_start":pending["line_start"],"line_end":pending["line_end"],
                    "raw_text":pending["partial"]})
        pending=None
    for line_no,raw in enumerate(str(text or "").splitlines(),1):
        line=ANSI_RE.sub("",raw).rstrip("\r")
        command=COMMAND_RE.match(line)
        if command:
            flush()
            requested=re.sub(r"\s+"," ",command.group(1).strip().lower())
            current_class=ALIASES.get(requested,requested); commands.append(requested); continue
        if PROMPT_RE.match(line) or line.strip().startswith("[BOT|"):
            flush(); current_class=None; continue
        start=START_RE.match(line)
        if start and current_class:
            flush()
            pending={"class_name":current_class,"type":start.group(1).title(),
                "level":int(start.group(2)),"partial":start.group(3).strip(),
                "line_start":line_no,"line_end":line_no}
            if COMPLETE_RE.match(pending["partial"]): flush()
            continue
        if pending is not None and line.strip():
            pending["partial"]+=" "+line.strip(); pending["line_end"]=line_no
            if COMPLETE_RE.match(pending["partial"]): flush()
    flush()
    unique={}
    for entry in entries: unique[(entry["class_name"],entry["type"],entry["name"])]=entry
    entries=sorted(unique.values(),key=lambda x:(x["class_name"],x["level"],x["type"],x["name"]))
    by_class={}
    for entry in entries: by_class[entry["class_name"]]=by_class.get(entry["class_name"],0)+1
    return {"requested_classes":commands,"classes":sorted(by_class),"skills_by_class":by_class,
            "entries":entries,"entry_count":len(entries)}

def import_slist_capture(db: Any, capture_path: str | Path) -> dict[str, Any]:
    """Idempotently upsert SLIST rows and retain per-entry hash and line provenance."""
    path=Path(capture_path); raw=path.read_bytes(); text=raw.decode("utf-8",errors="replace")
    source_hash=hashlib.sha256(raw).hexdigest(); parsed=parse_slist_capture(text)
    if not parsed["entries"]: raise ValueError(f"No SLIST skill records parsed from {path}")
    conn=db.conn
    conn.executescript("""
      CREATE TABLE IF NOT EXISTS slist_skill_source_evidence(
        id INTEGER PRIMARY KEY AUTOINCREMENT,source_path TEXT NOT NULL,source_sha256 TEXT NOT NULL,
        class_name TEXT NOT NULL,skill_type TEXT NOT NULL,skill_level INTEGER NOT NULL,
        skill_name TEXT NOT NULL,adept_pct INTEGER NOT NULL,source_line_start INTEGER NOT NULL,
        source_line_end INTEGER NOT NULL,raw_text TEXT NOT NULL,
        evidence_class TEXT NOT NULL DEFAULT 'historical_slist_capture',captured_at TEXT,
        UNIQUE(source_path,source_sha256,class_name,skill_type,skill_name,source_line_start));
    """)
    header=next((x.strip() for x in text.splitlines() if x.strip().lower().startswith("log session starting at ")),"")
    captured_at=None
    m=re.search(r"at (\d{2}:\d{2}:\d{2}) on \w+, (\d{1,2}) (\w+) (\d{4})",header,re.I)
    if m:
        try: captured_at=datetime.strptime(f"{m.group(2)} {m.group(3)} {m.group(4)} {m.group(1)}","%d %B %Y %H:%M:%S").isoformat()
        except ValueError: pass
    columns={str(row[1]) for row in conn.execute('PRAGMA table_info("skills")')}
    if not {"class","type","level","name","adept_pct"}.issubset(columns):
        raise RuntimeError("Operational skills table is missing required catalogue columns")
    for entry in parsed["entries"]:
        values={"class":entry["class_name"].title(),"type":entry["type"],"level":entry["level"],
            "name":entry["name"],"adept_pct":entry["adept_pct"],"updated_at":captured_at or "historical_slist_capture"}
        if "min_pos" in columns: values["min_pos"]=None
        if "required_style" in columns: values["required_style"]=None
        names=list(values)
        quoted=",".join('"'+n+'"' for n in names)
        placeholders=",".join("?" for _ in names)
        updates=",".join(f'"{n}"=excluded."{n}"' for n in names if n not in {"class","type","name"})
        conn.execute(f'INSERT INTO skills ({quoted}) VALUES ({placeholders}) ON CONFLICT("class","type","name") DO UPDATE SET {updates}',tuple(values[n] for n in names))
        conn.execute("INSERT OR IGNORE INTO slist_skill_source_evidence "
          "(source_path,source_sha256,class_name,skill_type,skill_level,skill_name,adept_pct,source_line_start,source_line_end,raw_text,captured_at) "
          "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
          (path.name,source_hash,values["class"],values["type"],values["level"],values["name"],values["adept_pct"],
           entry["line_start"],entry["line_end"],entry["raw_text"],captured_at))
    conn.commit()
    evidence=int(conn.execute("SELECT COUNT(*) FROM slist_skill_source_evidence WHERE source_path=? AND source_sha256=?",(path.name,source_hash)).fetchone()[0])
    return {"source_path":path.name,"source_sha256":source_hash,"captured_at":captured_at,
      "requested_class_commands":len(parsed["requested_classes"]),"requested_classes":parsed["requested_classes"],
      "normalized_classes":parsed["classes"],"class_count":len(parsed["classes"]),
      "skill_rows":parsed["entry_count"],"skills_by_class":parsed["skills_by_class"],
      "evidence_rows":evidence,"evidence_class":"historical_slist_capture_not_live_verified"}
