#!/usr/bin/env python3
"""Read-only Stage 0 Diagnostic Verifier for Dawn of Demise Bot (Windows & cross-platform).

Strictly read-only:
- Locates `dod_master.db` in the bot's actual working directory (never creates or modifies it).
- Opens SQLite strictly in read-only URI mode (`?mode=ro`, falling back to `immutable=1` only if needed).
- Checks for an existing pre-Stage-1 database backup (never creates one).
- Inspects `character_state`, `raw_logs`, `bot_kv` (`kill_switch_active`), `command_log`, and `rooms`.
- Verifies persistence of Loriska's `score`, `[BOT|...]`/`<BOTF|...>` prompt, and `look` output.
- Scans `raw_logs` and `dod_bot_live.log` for likely credentials/secrets (counts & PASS/FAIL only;
  NEVER prints secret values).
- Handles missing tables, columns, files, or unreadable permissions without crashing.
- Writes `Stage0_Verification_Report.txt` in the utility's directory.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Optional

REPORT_FILENAME = "Stage0_Verification_Report.txt"
DB_FILENAME = "dod_master.db"
LIVE_LOG_FILENAME = "dod_bot_live.log"
PROFILES_FILENAME = "dod_profiles.json"
CREDS_FILENAME = "dod_local_credentials.json"

_ANSI_STRIP_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07]*\x07")
_REDACT_MARKER_RE = re.compile(r"\*{2,}REDACTED\*{2,}|\[REDACTED\]|<REDACTED>", re.IGNORECASE)

# Pattern checks for accidental plaintext credential or token exposure (never prints matched text).
_SECRET_LINE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "env_secret_assignment",
        re.compile(
            r"(?i)\b(?:DOD_CHAR_PASSWORD|DOD_BRIDGE_TOKEN|BRIDGE_TOKEN|CHAR_PASSWORD)\s*=\s*([^\s#\"']+|\"[^\"]+\"|'[^']+')"
        ),
    ),
    (
        "json_secret_field",
        re.compile(
            r"(?i)\"(?:password|bridge_token|session_token|secret|api_key)\"\s*:\s*\"([^\"]+)\""
        ),
    ),
    (
        "auth_header_token",
        re.compile(
            r"(?i)\b(?:Authorization\s*:\s*Bearer|X-Bridge-Token\s*:)\s*([A-Za-z0-9._\-+/=]{6,})"
        ),
    ),
    (
        "password_prompt_with_inline_secret",
        re.compile(r"(?i)^\s*Password\s*:\s*(\S{3,})\s*$"),
    ),
    (
        "kv_password_token",
        re.compile(
            r"(?i)\b(?:password|passwd|bridge_token|session_token)\s*[:=]\s*([^\s,;\"']{4,})"
        ),
    ),
)

_SCORE_LOG_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bName\s*:\s*Loriska\b", re.IGNORECASE),
    re.compile(r"\bClass\s*:\s*[A-Za-z]+", re.IGNORECASE),
    re.compile(r"\bRace\s*:\s*[A-Za-z\-]+", re.IGNORECASE),
    re.compile(r"\bHitpoints\s*:\s*\d+\s*/\s*\d+", re.IGNORECASE),
    re.compile(r"\bTotal\s+Copper\s*:\s*[\d,]+", re.IGNORECASE),
)

_PROMPT_LOG_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\[BOT\|[^\]]*Room:<#?\d+>", re.IGNORECASE),
    re.compile(r"<BOTF\|[^>]*Room:<#?\d+>", re.IGNORECASE),
)

_LOOK_LOG_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bUnderground Hideout\b", re.IGNORECASE),
    re.compile(r"^\s*\[?\s*Exits:\s*[A-Za-z0-9 ,\-]+\]?\s*$", re.IGNORECASE),
    re.compile(r"\bThe Avatar of Hilorex\b", re.IGNORECASE),
)


def _strip_ansi(text: str) -> str:
    return _ANSI_STRIP_RE.sub("", str(text or ""))


def _fmt_mtime(path: Path) -> str:
    try:
        ts = path.stat().st_mtime
        dt_utc = datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
        dt_loc = datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S local")
        return f"{dt_loc} ({dt_utc})"
    except OSError:
        return "unknown"


def _fmt_size(path: Path) -> str:
    try:
        return f"{path.stat().st_size:,} bytes"
    except OSError:
        return "unknown size"


def _safe_read_text_lines(path: Path) -> tuple[Optional[list[str]], Optional[str]]:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
        return text.splitlines(), None
    except PermissionError as exc:
        return None, f"PermissionError: {exc}"
    except OSError as exc:
        return None, f"OSError: {exc}"


def _parse_env_non_secret_db_path(env_path: Path) -> Optional[str]:
    if not env_path.is_file():
        return None
    lines, _ = _safe_read_text_lines(env_path)
    if lines is None:
        return None
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        k, v = line.split("=", 1)
        if k.strip() == "DOD_DB_PATH":
            val = v.strip().strip('"').strip("'")
            if val:
                return val
    return None


def _load_in_memory_secrets(search_dirs: Iterable[Path]) -> tuple[list[str], list[str]]:
    """Load configured secrets in memory ONLY for presence scanning. Never returned to output."""
    secrets: list[str] = []
    sources_checked: list[str] = []
    seen_files: set[Path] = set()

    def _add_secret(val: Any) -> None:
        if isinstance(val, str):
            s = val.strip()
            if len(s) >= 4 and s not in secrets and s.lower() not in (
                "example_password",
                "changeme",
                "your_password_here",
            ):
                secrets.append(s)

    for folder in search_dirs:
        if not folder or not folder.is_dir():
            continue
        creds_path = (folder / CREDS_FILENAME).resolve()
        if creds_path not in seen_files and creds_path.is_file():
            seen_files.add(creds_path)
            try:
                raw = json.loads(creds_path.read_text(encoding="utf-8", errors="replace"))
                if isinstance(raw, dict):
                    chars = raw.get("characters")
                    if isinstance(chars, dict):
                        for entry in chars.values():
                            if isinstance(entry, dict):
                                _add_secret(entry.get("password"))
                    _add_secret(raw.get("password"))
                    _add_secret(raw.get("bridge_token"))
                sources_checked.append(f"{CREDS_FILENAME}:loaded")
            except PermissionError:
                sources_checked.append(f"{CREDS_FILENAME}:permission_denied")
            except Exception:
                sources_checked.append(f"{CREDS_FILENAME}:parse_error")

        env_path = (folder / ".env").resolve()
        if env_path not in seen_files and env_path.is_file():
            seen_files.add(env_path)
            lines, err = _safe_read_text_lines(env_path)
            if lines is None:
                sources_checked.append(f".env:unreadable({err})")
            else:
                for raw in lines:
                    line = raw.strip()
                    if not line or line.startswith("#") or "=" not in line:
                        continue
                    if line.startswith("export "):
                        line = line[7:].strip()
                    k, v = line.split("=", 1)
                    key_u = k.strip()
                    if key_u in ("DOD_CHAR_PASSWORD", "DOD_BRIDGE_TOKEN"):
                        val = v.strip()
                        if len(val) >= 2 and (
                            (val[0] == '"' and val[-1] == '"')
                            or (val[0] == "'" and val[-1] == "'")
                        ):
                            val = val[1:-1]
                        elif " #" in val:
                            val = val.split(" #", 1)[0].strip()
                        _add_secret(val)
                sources_checked.append(".env:loaded")

    return secrets, sources_checked


def _line_has_pattern_secret(text: str) -> bool:
    plain = _strip_ansi(text)
    if not plain.strip():
        return False
    for _, pat in _SECRET_LINE_PATTERNS:
        for m in pat.finditer(plain):
            captured = (m.group(1) if m.lastindex else m.group(0)).strip().strip('"').strip("'")
            if not captured:
                continue
            if _REDACT_MARKER_RE.search(captured):
                continue
            if set(captured) <= {"*", "."}:
                continue
            return True
    return False


def _line_has_configured_secret(text: str, secrets: list[str]) -> bool:
    if not secrets or not text:
        return False
    plain = _strip_ansi(text)
    for sec in secrets:
        if sec in text or sec in plain:
            return True
    return False


def _redact_preview(text: str, secrets: list[str], max_len: int = 120) -> str:
    clean = re.sub(r"\s+", " ", _strip_ansi(text)).strip()
    for sec in secrets:
        if sec and sec in clean:
            clean = clean.replace(sec, "***REDACTED***")
    for _, pat in _SECRET_LINE_PATTERNS:
        clean = pat.sub("***REDACTED***", clean)
    if len(clean) > max_len:
        clean = clean[: max_len - 3] + "..."
    return clean


def _find_database(explicit_dir: Optional[Path] = None) -> tuple[Optional[Path], list[Path], list[str]]:
    """Locate `dod_master.db` in the bot's actual directory (never the Hydrogen Linux container)."""
    script_dir = Path(__file__).resolve().parent
    cwd = Path.cwd().resolve()

    candidates_dirs: list[Path] = []
    for d in (
        explicit_dir.resolve() if explicit_dir else None,
        cwd,
        script_dir,
        script_dir.parent,
        cwd.parent,
    ):
        if d is not None and d.is_dir() and d not in candidates_dirs:
            candidates_dirs.append(d)

    checked_paths: list[str] = []

    # First check explicit DB filename overrides from .env in candidate dirs
    for d in candidates_dirs:
        env_db = _parse_env_non_secret_db_path(d / ".env")
        if env_db:
            p = Path(env_db)
            if not p.is_absolute():
                p = d / p
            checked_paths.append(str(p))
            if p.is_file():
                return p.resolve(), candidates_dirs, checked_paths

    # Next check standard dod_master.db in candidate dirs
    for d in candidates_dirs:
        p = d / DB_FILENAME
        checked_paths.append(str(p))
        if p.is_file():
            return p.resolve(), candidates_dirs, checked_paths

    return None, candidates_dirs, checked_paths


def _find_backups(db_dir: Path, db_name: str = DB_FILENAME) -> tuple[list[Path], list[str]]:
    """Look for existing pre-Stage-1 database backup files without creating any."""
    backups: list[Path] = []
    errors: list[str] = []
    seen: set[Path] = set()
    excluded = {
        db_name.lower(),
        f"{db_name.lower()}-wal",
        f"{db_name.lower()}-shm",
        f"{db_name.lower()}-journal",
    }
    stem = Path(db_name).stem.lower()
    backup_hint_tokens = ("bak", "backup", "pre", "stage", "copy", "snapshot", "orig")

    search_dirs = [db_dir]
    for sub in ("backup", "backups", "db_backups", "snapshots"):
        sub_p = db_dir / sub
        if sub_p.is_dir():
            search_dirs.append(sub_p)

    for folder in search_dirs:
        try:
            entries = sorted(folder.iterdir(), key=lambda p: p.name.lower())
        except PermissionError as exc:
            errors.append(f"Permission denied listing {folder}: {exc}")
            continue
        except OSError as exc:
            errors.append(f"Error listing {folder}: {exc}")
            continue

        for entry in entries:
            if not entry.is_file():
                continue
            low = entry.name.lower()
            if low in excluded:
                continue
            is_in_backup_dir = folder != db_dir
            matches_stem = stem in low
            matches_ext_or_hint = (
                any(tok in low for tok in backup_hint_tokens)
                or low.endswith((".bak", ".backup", ".db", ".sqlite", ".sqlite3", ".zip"))
            )
            if (matches_stem and matches_ext_or_hint) or (is_in_backup_dir and (matches_stem or low.endswith((".db", ".bak", ".sqlite", ".zip")))):
                resolved = entry.resolve()
                if resolved not in seen:
                    seen.add(resolved)
                    backups.append(entry)

    return backups, errors


def _open_sqlite_readonly(db_path: Path) -> tuple[Optional[sqlite3.Connection], str, Optional[str]]:
    """Open SQLite strictly read-only. Returns (conn, mode_used, error_msg)."""
    resolved = db_path.resolve()
    uri_base = resolved.as_uri()
    attempts = (
        ("uri_mode_ro", f"{uri_base}?mode=ro"),
        ("uri_mode_ro_immutable", f"{uri_base}?mode=ro&immutable=1"),
    )
    last_err: Optional[str] = None
    for mode_label, uri in attempts:
        try:
            conn = sqlite3.connect(uri, uri=True, timeout=2.0)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA query_only = ON;")
            # Verify SQLite can actually query schema cleanly
            conn.execute("SELECT name FROM sqlite_master LIMIT 1;").fetchall()
            return conn, mode_label, None
        except sqlite3.Error as exc:
            last_err = f"{mode_label}: {exc}"
        except OSError as exc:
            last_err = f"{mode_label}: {exc}"
    return None, "failed", last_err


def _table_exists(conn: sqlite3.Connection, table_name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name = ? LIMIT 1",
        (table_name,),
    ).fetchone()
    return row is not None


def _get_table_columns(conn: sqlite3.Connection, table_name: str) -> set[str]:
    try:
        rows = conn.execute(f'PRAGMA table_info("{table_name}")').fetchall()
        return {str(r["name"]) for r in rows}
    except sqlite3.Error:
        return set()


def _safe_select_cols(
    conn: sqlite3.Connection,
    table_name: str,
    wanted_cols: Iterable[str],
    where_sql: str = "",
    params: tuple[Any, ...] = (),
    order_sql: str = "",
    limit: Optional[int] = None,
) -> tuple[list[dict[str, Any]], set[str], list[str]]:
    if not _table_exists(conn, table_name):
        return [], set(), []
    existing_cols = _get_table_columns(conn, table_name)
    present = [c for c in wanted_cols if c in existing_cols]
    missing = [c for c in wanted_cols if c not in existing_cols]
    if not present:
        return [], existing_cols, missing
    cols_sql = ", ".join(f'"{c}"' for c in present)
    sql = f'SELECT {cols_sql} FROM "{table_name}"'
    if where_sql:
        sql += f" WHERE {where_sql}"
    if order_sql:
        sql += f" ORDER BY {order_sql}"
    if limit is not None:
        sql += f" LIMIT {int(limit)}"
    rows = conn.execute(sql, params).fetchall()
    return [{c: r[c] for c in present} for r in rows], existing_cols, missing


def _inspect_profile(search_dirs: list[Path]) -> dict[str, Any]:
    for d in search_dirs:
        p = d / PROFILES_FILENAME
        if p.is_file():
            try:
                data = json.loads(p.read_text(encoding="utf-8", errors="replace"))
            except PermissionError as exc:
                return {"status": "NOT VERIFIED", "detail": f"Permission denied reading {p}: {exc}"}
            except Exception as exc:
                return {"status": "FAIL", "detail": f"Could not parse {p}: {exc}"}
            if not isinstance(data, dict):
                return {"status": "FAIL", "detail": f"{p} is not a JSON object"}
            active_id = str(data.get("active_character") or "").strip()
            profiles = data.get("profiles") if isinstance(data.get("profiles"), dict) else {}
            entry = profiles.get(active_id) if active_id in profiles else None
            if not active_id or not isinstance(entry, dict):
                return {
                    "status": "FAIL",
                    "detail": f"{p}: active_character={active_id!r} missing from profiles",
                }
            char_name = str(entry.get("name") or active_id).strip()
            is_placeholder = (
                not char_name
                or char_name.lower() == "examplechar"
                or active_id.lower() == "example_char"
            )
            return {
                "status": "FAIL" if is_placeholder else "PASS",
                "path": str(p),
                "active_character": active_id,
                "name": char_name,
                "preferred_prompt_style": entry.get("preferred_prompt_style"),
                "is_placeholder": is_placeholder,
            }
    return {"status": "NOT VERIFIED", "detail": f"{PROFILES_FILENAME} not found in searched folders"}


def run_verification(target_dir: Optional[Path] = None) -> tuple[str, Path, str]:
    script_dir = Path(__file__).resolve().parent
    now_local = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    now_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")

    db_path, search_dirs, checked_paths = _find_database(target_dir)
    base_dir = db_path.parent if db_path is not None else (target_dir.resolve() if target_dir else script_dir)
    if base_dir not in search_dirs:
        search_dirs.insert(0, base_dir)

    report_dir = script_dir if os.access(script_dir, os.W_OK) else Path.cwd()
    report_path = report_dir / REPORT_FILENAME

    # Load secrets strictly in memory for leak scanning; NEVER serialize `secrets`.
    secrets, secret_sources = _load_in_memory_secrets(search_dirs)

    lines: list[str] = []
    criteria: dict[str, str] = {
        "1_profile": "NOT VERIFIED",
        "2_backup": "NOT VERIFIED",
        "3_character_state": "NOT VERIFIED",
        "4_raw_logs_persistence": "NOT VERIFIED",
        "5_secret_scan": "NOT VERIFIED",
        "6_command_gate_and_log": "NOT VERIFIED",
    }
    outstanding: list[str] = []

    try:
        # 1. Profile check
        prof = _inspect_profile(search_dirs)
        criteria["1_profile"] = prof["status"]
        if prof["status"] != "PASS":
            outstanding.append(f"Profile check ({prof['status']}): {prof.get('detail', '')}")

        # 2. Backup check (never create one)
        backups, backup_errs = _find_backups(base_dir, db_path.name if db_path else DB_FILENAME)
        if backups:
            criteria["2_backup"] = "PASS"
        elif backup_errs and db_path is None:
            criteria["2_backup"] = "NOT VERIFIED"
            outstanding.append("Backup check could not list directory due to permissions.")
        else:
            criteria["2_backup"] = "FAIL"
            outstanding.append("No pre-Stage-1 database backup file found (not created automatically).")

        # Database inspection
        db_open_mode = "not_opened"
        db_open_err: Optional[str] = None
        wal_note = ""

        state_summary: dict[str, Any] = {}
        state_missing_cols: list[str] = []
        raw_summary: dict[str, Any] = {}
        kv_summary: dict[str, Any] = {}
        cmd_summary: dict[str, Any] = {}
        rooms_summary: dict[str, Any] = {}

        if db_path is None:
            db_open_err = f"{DB_FILENAME} was not found in any searched folder."
            criteria["3_character_state"] = "FAIL"
            criteria["4_raw_logs_persistence"] = "FAIL"
            criteria["6_command_gate_and_log"] = "FAIL"
            outstanding.append(f"Locate {DB_FILENAME} (place utility in the bot's working directory).")
        else:
            wal_path = Path(str(db_path) + "-wal")
            shm_path = Path(str(db_path) + "-shm")
            if wal_path.is_file():
                try:
                    wal_sz = wal_path.stat().st_size
                    if wal_sz > 0:
                        wal_note = (
                            f"Active WAL file detected ({wal_path.name}: {wal_sz:,} bytes). "
                            "Close Python Brain before running if you want uncheckpointed writes flushed."
                        )
                except OSError:
                    pass

            conn, db_open_mode, db_open_err = _open_sqlite_readonly(db_path)
            if conn is None:
                criteria["3_character_state"] = "NOT VERIFIED"
                criteria["4_raw_logs_persistence"] = "NOT VERIFIED"
                criteria["6_command_gate_and_log"] = "NOT VERIFIED"
                outstanding.append(f"Could not open {db_path} read-only: {db_open_err}")
            else:
                if db_open_mode == "uri_mode_ro_immutable" and wal_note:
                    wal_note += " Opened with immutable=1 fallback, so uncheckpointed WAL pages may not be reflected."
                try:
                    # 3. character_state
                    if not _table_exists(conn, "character_state"):
                        state_summary = {"table_exists": False}
                        criteria["3_character_state"] = "FAIL"
                        outstanding.append("SQLite table `character_state` is missing.")
                    else:
                        wanted_state_cols = [
                            "id",
                            "char_name",
                            "race",
                            "class_name",
                            "level",
                            "hp_cur",
                            "hp_max",
                            "resource_type",
                            "resource_cur",
                            "resource_max",
                            "mv_cur",
                            "mv_max",
                            "xp_cur",
                            "xp_needed",
                            "total_copper",
                            "gold",
                            "glory",
                            "alignment",
                            "alignment_label",
                            "position",
                            "practice_points",
                            "train_points",
                            "room_vnum",
                            "room_title",
                            "room_area",
                            "room_key",
                            "in_combat",
                            "prompt_has_vnum",
                            "prompt_verified",
                            "last_prompt",
                            "updated_at",
                        ]
                        rows, existing_cols, state_missing_cols = _safe_select_cols(
                            conn,
                            "character_state",
                            wanted_state_cols,
                            where_sql="id = 1" if "id" in _get_table_columns(conn, "character_state") else "",
                            limit=1,
                        )
                        if not rows and "id" in existing_cols:
                            rows, existing_cols, state_missing_cols = _safe_select_cols(
                                conn, "character_state", wanted_state_cols, limit=1
                            )
                        row0 = rows[0] if rows else {}
                        char_low = str(row0.get("char_name") or "").strip().lower()
                        score_ok = bool(
                            (char_low == "loriska" or char_low.startswith("loriska "))
                            and row0.get("class_name")
                            and row0.get("level") is not None
                        )
                        prompt_ok = bool(
                            row0.get("hp_cur") is not None
                            and row0.get("mv_cur") is not None
                            and row0.get("room_vnum") is not None
                            and str(row0.get("last_prompt") or "").strip()
                        )
                        state_summary = {
                            "table_exists": True,
                            "row_found": bool(rows),
                            "row": row0,
                            "score_fields_persisted": score_ok,
                            "prompt_fields_persisted": prompt_ok,
                        }
                        if rows and score_ok and prompt_ok:
                            criteria["3_character_state"] = "PASS"
                        else:
                            criteria["3_character_state"] = "FAIL"
                            if not rows:
                                outstanding.append("`character_state` has no rows.")
                            else:
                                if not score_ok:
                                    outstanding.append("`character_state` is missing Loriska `score` fields (char_name/class_name/level).")
                                if not prompt_ok:
                                    outstanding.append("`character_state` is missing prompt vitals/room_vnum/last_prompt.")

                    # 4. raw_logs & rooms
                    if not _table_exists(conn, "raw_logs"):
                        raw_summary = {"table_exists": False}
                        criteria["4_raw_logs_persistence"] = "FAIL"
                        outstanding.append("SQLite table `raw_logs` is missing.")
                    else:
                        raw_cols = _get_table_columns(conn, "raw_logs")
                        total_raw = int(conn.execute("SELECT COUNT(*) FROM raw_logs").fetchone()[0])
                        min_ts, max_ts = None, None
                        if "ts" in raw_cols and total_raw > 0:
                            r_ts = conn.execute("SELECT MIN(ts), MAX(ts) FROM raw_logs").fetchone()
                            min_ts, max_ts = r_ts[0], r_ts[1]
                        by_kind: list[tuple[str, int]] = []
                        if "parsed_kind" in raw_cols and total_raw > 0:
                            for rk in conn.execute(
                                "SELECT COALESCE(parsed_kind, '<null>') AS k, COUNT(*) AS n "
                                "FROM raw_logs GROUP BY COALESCE(parsed_kind, '<null>') ORDER BY n DESC LIMIT 12"
                            ).fetchall():
                                by_kind.append((str(rk["k"]), int(rk["n"])))

                        score_hits = 0
                        prompt_hits = 0
                        look_hits = 0
                        look_title_hits = 0
                        look_exits_hits = 0
                        raw_pattern_secret_hits = 0
                        raw_cfg_secret_hits = 0

                        select_cols = [c for c in ("plain_text", "raw_ansi", "is_prompt", "parsed_kind") if c in raw_cols]
                        if select_cols:
                            col_expr = ", ".join(f'"{c}"' for c in select_cols)
                            cur = conn.execute(f"SELECT {col_expr} FROM raw_logs")
                            for r in cur:
                                plain_val = str(r["plain_text"] or "") if "plain_text" in select_cols else ""
                                ansi_val = str(r["raw_ansi"] or "") if "raw_ansi" in select_cols else ""
                                kind_val = str(r["parsed_kind"] or "") if "parsed_kind" in select_cols else ""
                                stripped = _strip_ansi(plain_val or ansi_val).strip()

                                if any(p.search(stripped) for p in _SCORE_LOG_PATTERNS):
                                    score_hits += 1
                                if any(p.search(stripped) for p in _PROMPT_LOG_PATTERNS):
                                    prompt_hits += 1
                                if _LOOK_LOG_PATTERNS[0].search(stripped):
                                    look_title_hits += 1
                                    look_hits += 1
                                elif _LOOK_LOG_PATTERNS[1].search(stripped) or kind_val == "room_exits":
                                    look_exits_hits += 1
                                    look_hits += 1
                                elif _LOOK_LOG_PATTERNS[2].search(stripped) or kind_val == "room_look":
                                    look_hits += 1

                                if _line_has_pattern_secret(plain_val) or _line_has_pattern_secret(ansi_val):
                                    raw_pattern_secret_hits += 1
                                if _line_has_configured_secret(plain_val, secrets) or _line_has_configured_secret(ansi_val, secrets):
                                    raw_cfg_secret_hits += 1

                        raw_summary = {
                            "table_exists": True,
                            "total_rows": total_raw,
                            "earliest_ts": min_ts,
                            "latest_ts": max_ts,
                            "by_kind": by_kind,
                            "score_marker_lines": score_hits,
                            "prompt_marker_lines": prompt_hits,
                            "look_marker_lines": look_hits,
                            "look_title_lines": look_title_hits,
                            "look_exits_lines": look_exits_hits,
                            "pattern_secret_hits": raw_pattern_secret_hits,
                            "configured_secret_hits": raw_cfg_secret_hits,
                        }
                        if total_raw > 0 and score_hits > 0 and prompt_hits > 0 and look_hits > 0:
                            criteria["4_raw_logs_persistence"] = "PASS"
                        else:
                            criteria["4_raw_logs_persistence"] = "FAIL"
                            if total_raw == 0:
                                outstanding.append("`raw_logs` is empty (0 rows).")
                            else:
                                if score_hits == 0:
                                    outstanding.append("Loriska `score` lines were not found in `raw_logs`.")
                                if prompt_hits == 0:
                                    outstanding.append("Prompt lines (`[BOT|...Room:<#...>]`) were not found in `raw_logs`.")
                                if look_hits == 0:
                                    outstanding.append("Manual `look` lines (`Underground Hideout` / `Exits:`) were not found in `raw_logs`.")

                    # Corroborating rooms check (informational)
                    if _table_exists(conn, "rooms"):
                        rm_cols = _get_table_columns(conn, "rooms")
                        total_rooms = int(conn.execute("SELECT COUNT(*) FROM rooms").fetchone()[0])
                        r1716, _, _ = _safe_select_cols(
                            conn,
                            "rooms",
                            ["room_key", "vnum", "title", "area", "visited", "last_seen"],
                            where_sql="vnum = 1716" if "vnum" in rm_cols else "",
                            limit=5,
                        )
                        exits_cnt = None
                        if _table_exists(conn, "room_exits"):
                            ex_cols = _get_table_columns(conn, "room_exits")
                            if "from_room_key" in ex_cols and r1716 and r1716[0].get("room_key"):
                                exits_cnt = int(
                                    conn.execute(
                                        "SELECT COUNT(*) FROM room_exits WHERE from_room_key = ?",
                                        (r1716[0]["room_key"],),
                                    ).fetchone()[0]
                                )
                        rooms_summary = {
                            "table_exists": True,
                            "total_rooms": total_rooms,
                            "room_1716": r1716,
                            "room_1716_exits_count": exits_cnt,
                        }
                    else:
                        rooms_summary = {"table_exists": False}

                    # 6a. bot_kv (kill_switch_active)
                    if not _table_exists(conn, "bot_kv"):
                        kv_summary = {"table_exists": False}
                    else:
                        kv_rows, _, _ = _safe_select_cols(
                            conn,
                            "bot_kv",
                            ["key", "value_json", "updated_at"],
                            where_sql="key = 'kill_switch_active'" if "key" in _get_table_columns(conn, "bot_kv") else "",
                            limit=1,
                        )
                        kv_val_raw = kv_rows[0].get("value_json") if kv_rows else None
                        kv_parsed: Any = None
                        if kv_val_raw is not None:
                            try:
                                kv_parsed = json.loads(str(kv_val_raw))
                            except Exception:
                                kv_parsed = kv_val_raw
                        kv_summary = {
                            "table_exists": True,
                            "row_found": bool(kv_rows),
                            "kill_switch_active": kv_parsed,
                            "updated_at": kv_rows[0].get("updated_at") if kv_rows else None,
                        }

                    # 6b. command_log
                    if not _table_exists(conn, "command_log"):
                        cmd_summary = {"table_exists": False}
                    else:
                        cmd_cols = _get_table_columns(conn, "command_log")
                        total_cmds = int(conn.execute("SELECT COUNT(*) FROM command_log").fetchone()[0])
                        outcome_counts: list[tuple[str, int]] = []
                        executed_count = 0
                        if "outcome" in cmd_cols and total_cmds > 0:
                            for oc in conn.execute(
                                "SELECT COALESCE(outcome, '<null>') AS o, COUNT(*) AS n "
                                "FROM command_log GROUP BY COALESCE(outcome, '<null>') ORDER BY n DESC"
                            ).fetchall():
                                o_str = str(oc["o"])
                                n_int = int(oc["n"])
                                outcome_counts.append((o_str, n_int))
                                if o_str.lower() in ("ok", "executed", "sent", "success"):
                                    executed_count += n_int
                        else:
                            executed_count = total_cmds

                        recent_cmds, _, _ = _safe_select_cols(
                            conn,
                            "command_log",
                            ["id", "ts", "command", "outcome", "cooldown_seconds", "error_detail"],
                            order_sql="id DESC" if "id" in cmd_cols else "",
                            limit=10,
                        )
                        cmd_summary = {
                            "table_exists": True,
                            "total_rows": total_cmds,
                            "executed_count": executed_count,
                            "outcome_counts": outcome_counts,
                            "recent_rows": recent_cmds,
                        }

                    ks_ok = kv_summary.get("table_exists") and (kv_summary.get("kill_switch_active") is True)
                    cmd_ok = cmd_summary.get("table_exists") and (int(cmd_summary.get("executed_count") or 0) == 0)
                    if ks_ok and cmd_ok:
                        criteria["6_command_gate_and_log"] = "PASS"
                    elif not kv_summary.get("table_exists") or not cmd_summary.get("table_exists"):
                        criteria["6_command_gate_and_log"] = "FAIL"
                        outstanding.append("Missing `bot_kv` or `command_log` table in SQLite.")
                    else:
                        criteria["6_command_gate_and_log"] = "FAIL"
                        if not ks_ok:
                            outstanding.append(
                                f"`bot_kv.kill_switch_active` is {kv_summary.get('kill_switch_active')!r} (expected True)."
                            )
                        if not cmd_ok:
                            outstanding.append(
                                f"`command_log` shows {cmd_summary.get('executed_count')} executed command(s) (expected 0 for Stage 0)."
                            )
                except sqlite3.Error as exc:
                    outstanding.append(f"SQLite read error during inspection: {exc}")
                finally:
                    try:
                        conn.close()
                    except Exception:
                        pass

        # 5. Live log & combined secret check
        live_log_files: list[Path] = []
        for candidate_name in (
            LIVE_LOG_FILENAME,
            f"{LIVE_LOG_FILENAME}.1",
            f"{LIVE_LOG_FILENAME}.2",
            f"{LIVE_LOG_FILENAME}.3",
        ):
            lp = base_dir / candidate_name
            if lp.is_file():
                live_log_files.append(lp)

        live_log_scanned = 0
        live_log_pattern_hits = 0
        live_log_cfg_hits = 0
        live_log_errors: list[str] = []
        for lp in live_log_files:
            log_lines, lerr = _safe_read_text_lines(lp)
            if log_lines is None:
                live_log_errors.append(f"{lp.name}: {lerr}")
                continue
            for ln in log_lines:
                live_log_scanned += 1
                if _line_has_pattern_secret(ln):
                    live_log_pattern_hits += 1
                if _line_has_configured_secret(ln, secrets):
                    live_log_cfg_hits += 1

        raw_checked = bool(raw_summary.get("table_exists"))
        raw_pat = int(raw_summary.get("pattern_secret_hits", 0)) if raw_checked else 0
        raw_cfg = int(raw_summary.get("configured_secret_hits", 0)) if raw_checked else 0
        total_secret_hits = raw_pat + raw_cfg + live_log_pattern_hits + live_log_cfg_hits

        if total_secret_hits > 0:
            criteria["5_secret_scan"] = "FAIL"
            outstanding.append(
                f"Potential credential/secret leak detected ({total_secret_hits} total match count; values hidden)."
            )
        elif not raw_checked:
            criteria["5_secret_scan"] = "NOT VERIFIED"
            outstanding.append("`raw_logs` secret scan could not be performed.")
        elif live_log_errors:
            criteria["5_secret_scan"] = "NOT VERIFIED"
            outstanding.append("Could not read `dod_bot_live.log` for secret scan.")
        elif not live_log_files:
            # raw_logs verified clean, dod_bot_live.log not present in folder
            criteria["5_secret_scan"] = "PASS (raw_logs clean; dod_bot_live.log not present)"
        else:
            criteria["5_secret_scan"] = "PASS"

        # Determine overall verdict
        all_pass = all(v == "PASS" or v.startswith("PASS ") for v in criteria.values())
        if not live_log_files:
            # Keep strict clarity if dod_bot_live.log was absent
            pass
        overall_status = (
            "STAGE 0 COMPLETE — ALL CHECKS PASSED"
            if all_pass and not outstanding
            else "STAGE 0 INCOMPLETE — ACTION OR REVIEW REQUIRED"
        )

        # Build report text
        lines.append("=" * 72)
        lines.append("DAWN OF DEMISE BOT — STAGE 0 READ-ONLY VERIFICATION REPORT")
        lines.append("=" * 72)
        lines.append(f"Generated          : {now_local} ({now_utc})")
        lines.append(f"Utility Directory  : {script_dir}")
        lines.append(f"Working Directory  : {Path.cwd().resolve()}")
        lines.append(f"Bot Directory Used : {base_dir}")
        lines.append(f"Database Path      : {db_path if db_path else 'NOT FOUND'}")
        lines.append(f"SQLite Open Mode   : {db_open_mode}" + (f" (error: {db_open_err})" if db_open_err else ""))
        if wal_note:
            lines.append(f"WAL Notice         : {wal_note}")
        lines.append(f"Report Output File : {report_path}")
        lines.append("")
        lines.append(f"OVERALL VERDICT    : {overall_status}")
        lines.append("-" * 72)
        lines.append("CRITERIA SUMMARY:")
        lines.append(f"  1. Active profile (loriska, non-placeholder) : {criteria['1_profile']}")
        lines.append(f"  2. Pre-Stage-1 DB backup exists (read-only)  : {criteria['2_backup']}")
        lines.append(f"  3. character_state (score + prompt)          : {criteria['3_character_state']}")
        lines.append(f"  4. raw_logs (score, prompt, look persisted)  : {criteria['4_raw_logs_persistence']}")
        lines.append(f"  5. Secret/credential absence check           : {criteria['5_secret_scan']}")
        lines.append(f"  6. CommandGate kill switch & command_log     : {criteria['6_command_gate_and_log']}")
        lines.append("")

        if outstanding:
            lines.append("OUTSTANDING ITEMS:")
            for item in outstanding:
                lines.append(f"  - {item}")
            lines.append("")

        lines.append("-" * 72)
        lines.append("[1] ACTIVE PROFILE CHECK")
        if prof.get("path"):
            lines.append(
                f"  File: {prof['path']} | active_character={prof.get('active_character')} | "
                f"name={prof.get('name')} | placeholder={prof.get('is_placeholder')} | "
                f"prompt_style={prof.get('preferred_prompt_style')}"
            )
        else:
            lines.append(f"  {prof.get('detail', 'No profile metadata found.')}")
        lines.append("")

        lines.append("[2] PRE-STAGE-1 DATABASE BACKUP CHECK (NO BACKUP CREATED)")
        if backups:
            lines.append(f"  Found {len(backups)} existing backup file(s):")
            for b in backups:
                lines.append(f"    - {b} ({_fmt_size(b)}, modified {_fmt_mtime(b)})")
        else:
            lines.append("  No existing pre-Stage-1 database backup file found in bot directory or backup subfolders.")
        if backup_errs:
            for e in backup_errs:
                lines.append(f"  Warning: {e}")
        lines.append("")

        lines.append("[3] CHARACTER_STATE INSPECTION")
        if db_path is None:
            lines.append("  Database not found. Searched paths:")
            for cp in checked_paths:
                lines.append(f"    - {cp}")
        elif not state_summary.get("table_exists"):
            lines.append("  Table `character_state` does not exist or could not be read.")
        elif not state_summary.get("row_found"):
            lines.append("  Table `character_state` exists, but contains 0 rows.")
        else:
            r = state_summary["row"]
            lines.append(
                f"  char_name={r.get('char_name')!r}, race={r.get('race')!r}, "
                f"class_name={r.get('class_name')!r}, level={r.get('level')!r}"
            )
            lines.append(
                f"  hp={r.get('hp_cur')}/{r.get('hp_max')}, "
                f"resource({r.get('resource_type')})={r.get('resource_cur')}/{r.get('resource_max')}, "
                f"mv={r.get('mv_cur')}/{r.get('mv_max')}"
            )
            lines.append(
                f"  xp={r.get('xp_cur')}/{r.get('xp_needed')}, "
                f"total_copper={r.get('total_copper')}, gold={r.get('gold')}, "
                f"position={r.get('position')!r}, alignment={r.get('alignment_label') or r.get('alignment')!r}"
            )
            lines.append(
                f"  room_vnum={r.get('room_vnum')}, room_key={r.get('room_key')!r}, "
                f"room_title={r.get('room_title')!r}, room_area={r.get('room_area')!r}"
            )
            lines.append(
                f"  in_combat={r.get('in_combat')}, prompt_has_vnum={r.get('prompt_has_vnum')}, "
                f"prompt_verified={r.get('prompt_verified')}, updated_at={r.get('updated_at')!r}"
            )
            lines.append(f"  last_prompt={_redact_preview(str(r.get('last_prompt') or ''), secrets, 140)!r}")
            lines.append(
                f"  Score fields persisted: {state_summary.get('score_fields_persisted')} | "
                f"Prompt fields persisted: {state_summary.get('prompt_fields_persisted')}"
            )
            if state_missing_cols:
                lines.append(f"  Note: older schema missing optional columns: {', '.join(state_missing_cols)}")
        lines.append("")

        lines.append("[4] RAW_LOGS & ROOM PERSISTENCE")
        if not raw_summary.get("table_exists"):
            lines.append("  Table `raw_logs` does not exist or could not be inspected.")
        else:
            lines.append(
                f"  total_rows={raw_summary['total_rows']} | "
                f"earliest_ts={raw_summary.get('earliest_ts')!r} | latest_ts={raw_summary.get('latest_ts')!r}"
            )
            if raw_summary.get("by_kind"):
                kind_str = ", ".join(f"{k}={n}" for k, n in raw_summary["by_kind"])
                lines.append(f"  parsed_kind breakdown (top 12): {kind_str}")
            lines.append(
                f"  Persisted markers -> score_lines={raw_summary['score_marker_lines']}, "
                f"prompt_lines={raw_summary['prompt_marker_lines']}, "
                f"look_lines={raw_summary['look_marker_lines']} "
                f"(title={raw_summary['look_title_lines']}, exits={raw_summary['look_exits_lines']})"
            )
        if rooms_summary.get("table_exists"):
            lines.append(
                f"  rooms table: total_rooms={rooms_summary.get('total_rooms')}, "
                f"room_1716_rows={len(rooms_summary.get('room_1716') or [])}, "
                f"room_1716_exits={rooms_summary.get('room_1716_exits_count')}"
            )
            if not rooms_summary.get("room_1716"):
                lines.append(
                    "  Note: manual `look` while #botstop is active logs lines to `raw_logs` only "
                    "(it does not trigger active `mapper.sync_current_room()`)."
                )
        lines.append("")

        lines.append("[5] CREDENTIAL & SECRET EXPOSURE SCAN (COUNTS & PASS/FAIL ONLY)")
        lines.append(
            f"  Configured local secret sources checked (in-memory only, never printed): "
            f"{', '.join(secret_sources) if secret_sources else 'none_found'}"
        )
        if raw_summary.get("table_exists"):
            lines.append(
                f"  raw_logs ({raw_summary['total_rows']} rows): "
                f"pattern_hits={raw_summary['pattern_secret_hits']}, "
                f"configured_secret_hits={raw_summary['configured_secret_hits']} -> "
                f"{'PASS' if (raw_summary['pattern_secret_hits'] + raw_summary['configured_secret_hits']) == 0 else 'FAIL'}"
            )
        else:
            lines.append("  raw_logs: NOT VERIFIED (table unavailable)")

        if live_log_files:
            lines.append(
                f"  dod_bot_live.log ({len(live_log_files)} file(s), {live_log_scanned} lines): "
                f"pattern_hits={live_log_pattern_hits}, "
                f"configured_secret_hits={live_log_cfg_hits} -> "
                f"{'PASS' if (live_log_pattern_hits + live_log_cfg_hits) == 0 and not live_log_errors else 'FAIL'}"
            )
        else:
            lines.append(f"  dod_bot_live.log: file not found in {base_dir} (skipped).")
        for le in live_log_errors:
            lines.append(f"  Live log read error: {le}")
        lines.append("")

        lines.append("[6] COMMAND_GATE / KILL SWITCH & COMMAND_LOG")
        if kv_summary.get("table_exists"):
            lines.append(
                f"  bot_kv.kill_switch_active: row_found={kv_summary.get('row_found')}, "
                f"value={kv_summary.get('kill_switch_active')!r}, updated_at={kv_summary.get('updated_at')!r}"
            )
        else:
            lines.append("  bot_kv: table unavailable.")

        if cmd_summary.get("table_exists"):
            lines.append(
                f"  command_log: total_rows={cmd_summary['total_rows']}, "
                f"executed_ok_count={cmd_summary['executed_count']}"
            )
            if cmd_summary.get("outcome_counts"):
                oc_str = ", ".join(f"{o}={n}" for o, n in cmd_summary["outcome_counts"])
                lines.append(f"  command_log outcomes: {oc_str}")
            else:
                lines.append("  command_log outcomes: none (0 commands recorded)")
            if cmd_summary.get("recent_rows"):
                lines.append("  Most recent command_log entries (up to 10, redacted):")
                for cr in cmd_summary["recent_rows"]:
                    cmd_txt = _redact_preview(str(cr.get("command") or ""), secrets, 60)
                    err_txt = _redact_preview(str(cr.get("error_detail") or ""), secrets, 80)
                    lines.append(
                        f"    - id={cr.get('id')} ts={cr.get('ts')!r} cmd={cmd_txt!r} "
                        f"outcome={cr.get('outcome')!r} err={err_txt!r}"
                    )
        else:
            lines.append("  command_log: table unavailable.")
        lines.append("=" * 72)

    finally:
        # Clear in-memory secret copies promptly
        secrets.clear()

    report_text = "\n".join(lines) + "\n"
    try:
        report_path.write_text(report_text, encoding="utf-8")
    except OSError as exc:
        fallback = Path.cwd() / REPORT_FILENAME
        try:
            fallback.write_text(report_text, encoding="utf-8")
            report_path = fallback
        except OSError as exc2:
            print(f"[ERROR] Could not write report file: {exc} / {exc2}", file=sys.stderr)

    return report_text, report_path, overall_status


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Dawn of Demise Bot — Read-Only Stage 0 Verification Utility"
    )
    parser.add_argument(
        "--dir",
        default=None,
        help="Optional bot directory path containing dod_master.db",
    )
    args = parser.parse_args()
    target_dir = Path(args.dir) if args.dir else None
    report_text, report_path, overall_status = run_verification(target_dir)
    print(report_text)
    print(f"Report saved to: {report_path}")
    return 0 if overall_status.startswith("STAGE 0 COMPLETE") else 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        print(f"[ERROR] Unexpected error during read-only Stage 0 check: {exc}", file=sys.stderr)
        sys.exit(2)
