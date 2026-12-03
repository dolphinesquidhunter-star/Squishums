"""SQLite persistence layer for dod_master.db.

Ground Rules enforced:
- Every module is resumable; all state lives in SQLite.
- Keep raw ANSI text and stripped plain text for all logs/captures.
- Key rooms by (vnum, title, area) because vnums can be reused.
- Store directed edges in `room_exits` with verified flag, door/lock state.
- Log all unrecognized/uncertain lines into unknown_lines instead of guessing.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


SCHEMA_SQL = """
PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS raw_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    raw_ansi TEXT NOT NULL,
    plain_text TEXT NOT NULL,
    is_prompt INTEGER NOT NULL DEFAULT 0,
    parsed_kind TEXT
);

CREATE TABLE IF NOT EXISTS unknown_lines (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    raw_ansi TEXT NOT NULL,
    plain_text TEXT NOT NULL,
    context_mode TEXT NOT NULL,
    room_vnum INTEGER,
    in_combat INTEGER NOT NULL DEFAULT 0,
    resolved INTEGER NOT NULL DEFAULT 0,
    resolution_note TEXT
);

CREATE TABLE IF NOT EXISTS rooms (
    room_key TEXT PRIMARY KEY, -- "{vnum}::{title}::{area}"
    vnum INTEGER NOT NULL,
    title TEXT NOT NULL,
    area TEXT NOT NULL,
    description TEXT,
    exits_raw TEXT,
    sector TEXT,
    items_seen_json TEXT NOT NULL DEFAULT '[]',
    mobs_seen_json TEXT NOT NULL DEFAULT '[]',
    raw_ansi_look TEXT,
    flags TEXT,
    dangerous INTEGER NOT NULL DEFAULT 0,
    danger_reason TEXT,
    visited INTEGER NOT NULL DEFAULT 0,
    first_seen TEXT NOT NULL,
    last_seen TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_rooms_vnum ON rooms(vnum);

-- Directed edges over verified exits only for A*/Dijkstra pathfinding
CREATE TABLE IF NOT EXISTS room_exits (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    from_room_key TEXT NOT NULL,
    direction TEXT NOT NULL,
    to_room_key TEXT,
    to_vnum INTEGER,
    door_name TEXT,
    is_closed INTEGER NOT NULL DEFAULT 0,
    is_locked INTEGER NOT NULL DEFAULT 0,
    key_used TEXT,
    is_secret INTEGER NOT NULL DEFAULT 0,
    discover_command TEXT,
    verified INTEGER NOT NULL DEFAULT 0,
    blocked_reason TEXT,
    UNIQUE(from_room_key, direction),
    FOREIGN KEY(from_room_key) REFERENCES rooms(room_key)
);

CREATE TABLE IF NOT EXISTS secret_discoveries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    room_key TEXT NOT NULL,
    keyword_matched TEXT NOT NULL,
    command_used TEXT NOT NULL,
    result_plain TEXT NOT NULL,
    discovered_exit_dir TEXT,
    discovered_at TEXT NOT NULL,
    UNIQUE(room_key, keyword_matched, command_used)
);

-- Task 1: Keyed by primary (first) keyword; stores all aliases, level, and full raw/plain text.
CREATE TABLE IF NOT EXISTS help_topics (
    primary_keyword TEXT PRIMARY KEY,
    min_level INTEGER NOT NULL,
    aliases_json TEXT NOT NULL,
    keywords_raw TEXT NOT NULL,
    body_raw_ansi TEXT,
    body_plain TEXT,
    hlist_level_seen INTEGER,
    captured_at TEXT
);

-- Task 2: skills(class, type, level, name, adept_pct)
CREATE TABLE IF NOT EXISTS skills (
    class TEXT NOT NULL,
    type TEXT NOT NULL, -- Spell, Skill, Weapon, Tongue
    level INTEGER NOT NULL,
    name TEXT NOT NULL,
    adept_pct INTEGER NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY(class, type, name)
);

CREATE TABLE IF NOT EXISTS class_crawl_status (
    class_name TEXT PRIMARY KEY,
    class_index INTEGER,
    status TEXT NOT NULL DEFAULT 'pending', -- pending | done | refused_wrong_class
    refusal_message TEXT,
    attempts INTEGER NOT NULL DEFAULT 0,
    last_character_class TEXT,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS crawl_coverage (
    crawl_name TEXT PRIMARY KEY,
    max_level_covered INTEGER NOT NULL DEFAULT -1,
    status TEXT NOT NULL DEFAULT 'pending', -- pending | in_progress | done
    last_run_at TEXT,
    notes TEXT
);

CREATE TABLE IF NOT EXISTS command_captures (
    command TEXT PRIMARY KEY,
    raw_ansi TEXT NOT NULL,
    plain_text TEXT NOT NULL,
    captured_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS areas (
    name TEXT PRIMARY KEY,
    raw_line TEXT NOT NULL,
    level_range TEXT,
    avg_mob_level INTEGER,
    rec_min_level INTEGER,
    rec_max_level INTEGER,
    author TEXT,
    captured_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS deities (
    name TEXT PRIMARY KEY,
    raw_line TEXT NOT NULL,
    captured_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS quests (
    name TEXT PRIMARY KEY,
    raw_line TEXT NOT NULL,
    captured_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS clans (
    name TEXT PRIMARY KEY,
    raw_line TEXT NOT NULL,
    captured_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS socials_headers (
    social_name TEXT PRIMARY KEY,
    captured_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS race_class_allowed (
    race_name TEXT NOT NULL,
    class_name TEXT NOT NULL,
    allowed INTEGER,
    source_help_topic TEXT,
    updated_at TEXT NOT NULL,
    PRIMARY KEY(race_name, class_name)
);

CREATE TABLE IF NOT EXISTS alignment_rules (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    scope_type TEXT NOT NULL,
    scope_name TEXT NOT NULL,
    min_align INTEGER,
    max_align INTEGER,
    notes TEXT,
    source_help_topic TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(scope_type, scope_name)
);

CREATE TABLE IF NOT EXISTS character_state (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    char_name TEXT,
    race TEXT,
    class_name TEXT,
    level INTEGER,
    hp_cur INTEGER,
    hp_max INTEGER,
    resource_type TEXT, -- 'm' | 'bp' | 'psi'
    resource_cur INTEGER,
    resource_max INTEGER,
    mv_cur INTEGER,
    mv_max INTEGER,
    alignment INTEGER,
    xp_cur INTEGER,
    xp_needed INTEGER,
    time_of_day TEXT,
    in_combat INTEGER NOT NULL DEFAULT 0,
    opponent_condition TEXT,
    room_vnum INTEGER,
    room_title TEXT,
    room_area TEXT,
    room_key TEXT,
    prompt_original TEXT,
    fprompt_original TEXT,
    prompt_verified INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS combat_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    event_type TEXT NOT NULL,
    actor TEXT,
    target TEXT,
    verb TEXT,
    message_plain TEXT NOT NULL,
    room_vnum INTEGER
);

CREATE TABLE IF NOT EXISTS bot_kv (
    key TEXT PRIMARY KEY,
    value_json TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
"""


class BotDatabase:
    def __init__(self, db_path: str | Path) -> None:
        self.db_path = str(db_path)
        self.conn = sqlite3.connect(self.db_path)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA_SQL)
        self._ensure_singleton_state()
        self.conn.commit()

    def _ensure_singleton_state(self) -> None:
        self.conn.execute(
            """
            INSERT OR IGNORE INTO character_state (id, in_combat, prompt_verified, updated_at)
            VALUES (1, 0, 0, ?)
            """,
            (utc_now_iso(),),
        )

    def close(self) -> None:
        self.conn.close()

    def log_raw_line(
        self, raw_ansi: str, plain_text: str, is_prompt: bool, parsed_kind: Optional[str]
    ) -> int:
        cur = self.conn.execute(
            """
            INSERT INTO raw_logs (ts, raw_ansi, plain_text, is_prompt, parsed_kind)
            VALUES (?, ?, ?, ?, ?)
            """,
            (utc_now_iso(), raw_ansi, plain_text, 1 if is_prompt else 0, parsed_kind),
        )
        self.conn.commit()
        return int(cur.lastrowid)

    def log_unknown_line(
        self,
        raw_ansi: str,
        plain_text: str,
        context_mode: str,
        room_vnum: Optional[int] = None,
        in_combat: bool = False,
    ) -> int:
        cur = self.conn.execute(
            """
            INSERT INTO unknown_lines (
                ts, raw_ansi, plain_text, context_mode, room_vnum, in_combat
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                utc_now_iso(),
                raw_ansi,
                plain_text,
                context_mode,
                room_vnum,
                1 if in_combat else 0,
            ),
        )
        self.conn.commit()
        return int(cur.lastrowid)

    def update_character_vitals(self, **fields: Any) -> None:
        if not fields:
            return
        fields["updated_at"] = utc_now_iso()
        cols = ", ".join(f"{k} = ?" for k in fields)
        vals = list(fields.values())
        self.conn.execute(f"UPDATE character_state SET {cols} WHERE id = 1", vals)
        self.conn.commit()

    def get_character_state(self) -> dict[str, Any]:
        row = self.conn.execute("SELECT * FROM character_state WHERE id = 1").fetchone()
        return dict(row) if row else {}

    def upsert_room(
        self,
        vnum: int,
        title: str,
        area: str,
        description: Optional[str] = None,
        exits_raw: Optional[str] = None,
        sector: Optional[str] = None,
        items_seen: Optional[list[str]] = None,
        mobs_seen: Optional[list[str]] = None,
        raw_ansi_look: Optional[str] = None,
        visited: bool = True,
    ) -> str:
        room_key = f"{vnum}::{title}::{area}"
        now = utc_now_iso()
        items_json = json.dumps(items_seen) if items_seen is not None else "[]"
        mobs_json = json.dumps(mobs_seen) if mobs_seen is not None else "[]"
        self.conn.execute(
            """
            INSERT INTO rooms (
                room_key, vnum, title, area, description, exits_raw, sector,
                items_seen_json, mobs_seen_json, raw_ansi_look, visited, first_seen, last_seen
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(room_key) DO UPDATE SET
                description = COALESCE(excluded.description, rooms.description),
                exits_raw = COALESCE(excluded.exits_raw, rooms.exits_raw),
                sector = COALESCE(excluded.sector, rooms.sector),
                items_seen_json = CASE WHEN excluded.items_seen_json != '[]' THEN excluded.items_seen_json ELSE rooms.items_seen_json END,
                mobs_seen_json = CASE WHEN excluded.mobs_seen_json != '[]' THEN excluded.mobs_seen_json ELSE rooms.mobs_seen_json END,
                raw_ansi_look = COALESCE(excluded.raw_ansi_look, rooms.raw_ansi_look),
                visited = MAX(rooms.visited, excluded.visited),
                last_seen = excluded.last_seen
            """,
            (
                room_key,
                vnum,
                title,
                area,
                description,
                exits_raw,
                sector,
                items_json,
                mobs_json,
                raw_ansi_look,
                1 if visited else 0,
                now,
                now,
            ),
        )
        self.conn.commit()
        return room_key

    def get_room(self, room_key: str) -> Optional[dict[str, Any]]:
        row = self.conn.execute(
            "SELECT * FROM rooms WHERE room_key = ?", (room_key,)
        ).fetchone()
        return dict(row) if row else None

    def get_rooms_by_vnum(self, vnum: int) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM rooms WHERE vnum = ?", (vnum,)
        ).fetchall()
        return [dict(r) for r in rows]

    def flag_room_dangerous(self, room_key: str, reason: str) -> None:
        self.conn.execute(
            "UPDATE rooms SET dangerous = 1, danger_reason = ? WHERE room_key = ?",
            (reason, room_key),
        )
        self.conn.commit()

    def detect_vnum_reuse(self, vnum: int, title: str, area: str) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT room_key, title, area FROM rooms WHERE vnum = ? AND (title != ? OR area != ?)",
            (vnum, title, area),
        ).fetchall()
        return [dict(r) for r in rows]

    def upsert_room_exit(
        self,
        from_room_key: str,
        direction: str,
        to_room_key: Optional[str] = None,
        to_vnum: Optional[int] = None,
        door_name: Optional[str] = None,
        is_closed: bool = False,
        is_locked: bool = False,
        key_used: Optional[str] = None,
        is_secret: bool = False,
        discover_command: Optional[str] = None,
        verified: bool = False,
        blocked_reason: Optional[str] = None,
    ) -> None:
        self.conn.execute(
            """
            INSERT INTO room_exits (
                from_room_key, direction, to_room_key, to_vnum, door_name,
                is_closed, is_locked, key_used, is_secret, discover_command, verified, blocked_reason
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(from_room_key, direction) DO UPDATE SET
                to_room_key = COALESCE(excluded.to_room_key, room_exits.to_room_key),
                to_vnum = COALESCE(excluded.to_vnum, room_exits.to_vnum),
                door_name = COALESCE(excluded.door_name, room_exits.door_name),
                is_closed = excluded.is_closed,
                is_locked = excluded.is_locked,
                key_used = COALESCE(excluded.key_used, room_exits.key_used),
                is_secret = MAX(room_exits.is_secret, excluded.is_secret),
                discover_command = COALESCE(excluded.discover_command, room_exits.discover_command),
                verified = MAX(room_exits.verified, excluded.verified),
                blocked_reason = excluded.blocked_reason
            """,
            (
                from_room_key,
                direction.lower(),
                to_room_key,
                to_vnum,
                door_name,
                1 if is_closed else 0,
                1 if is_locked else 0,
                key_used,
                1 if is_secret else 0,
                discover_command,
                1 if verified else 0,
                blocked_reason,
            ),
        )
        self.conn.commit()

    def get_room_exits(self, from_room_key: str) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM room_exits WHERE from_room_key = ? ORDER BY direction ASC",
            (from_room_key,),
        ).fetchall()
        return [dict(r) for r in rows]

    def get_all_verified_edges(self) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            """
            SELECT e.*, r_to.area AS to_area, r_to.dangerous AS to_dangerous,
                   a.rec_min_level AS to_rec_min_level, a.avg_mob_level AS to_avg_mob_level
            FROM room_exits e
            LEFT JOIN rooms r_to ON e.to_room_key = r_to.room_key
            LEFT JOIN areas a ON r_to.area = a.name
            WHERE e.verified = 1 AND e.to_room_key IS NOT NULL
            """
        ).fetchall()
        return [dict(r) for r in rows]

    def get_unexplored_exits_from(self, from_room_key: str) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            """
            SELECT * FROM room_exits
            WHERE from_room_key = ?
              AND verified = 0
              AND blocked_reason IS NULL
              AND is_locked = 0
            ORDER BY id ASC
            """,
            (from_room_key,),
        ).fetchall()
        return [dict(r) for r in rows]

    def find_rooms_with_unexplored_exits(self) -> list[str]:
        rows = self.conn.execute(
            """
            SELECT DISTINCT e.from_room_key
            FROM room_exits e
            JOIN rooms r ON r.room_key = e.from_room_key
            WHERE e.verified = 0
              AND e.blocked_reason IS NULL
              AND e.is_locked = 0
              AND r.dangerous = 0
            """
        ).fetchall()
        return [r["from_room_key"] for r in rows]

    def record_secret_discovery(
        self,
        room_key: str,
        keyword_matched: str,
        command_used: str,
        result_plain: str,
        discovered_exit_dir: Optional[str] = None,
    ) -> None:
        self.conn.execute(
            """
            INSERT INTO secret_discoveries (
                room_key, keyword_matched, command_used, result_plain, discovered_exit_dir, discovered_at
            ) VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(room_key, keyword_matched, command_used) DO UPDATE SET
                result_plain = excluded.result_plain,
                discovered_exit_dir = COALESCE(excluded.discovered_exit_dir, secret_discoveries.discovered_exit_dir),
                discovered_at = excluded.discovered_at
            """,
            (room_key, keyword_matched, command_used, result_plain, discovered_exit_dir, utc_now_iso()),
        )
        self.conn.commit()

    def upsert_help_topic(
        self,
        primary_keyword: str,
        min_level: int,
        aliases: list[str],
        keywords_raw: str,
        body_raw_ansi: Optional[str] = None,
        body_plain: Optional[str] = None,
        hlist_level_seen: Optional[int] = None,
    ) -> None:
        now = utc_now_iso() if body_plain is not None else None
        self.conn.execute(
            """
            INSERT INTO help_topics (
                primary_keyword, min_level, aliases_json, keywords_raw,
                body_raw_ansi, body_plain, hlist_level_seen, captured_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(primary_keyword) DO UPDATE SET
                min_level = MIN(help_topics.min_level, excluded.min_level),
                aliases_json = excluded.aliases_json,
                keywords_raw = excluded.keywords_raw,
                body_raw_ansi = COALESCE(excluded.body_raw_ansi, help_topics.body_raw_ansi),
                body_plain = COALESCE(excluded.body_plain, help_topics.body_plain),
                hlist_level_seen = COALESCE(excluded.hlist_level_seen, help_topics.hlist_level_seen),
                captured_at = COALESCE(excluded.captured_at, help_topics.captured_at)
            """,
            (
                primary_keyword,
                min_level,
                json.dumps(aliases),
                keywords_raw,
                body_raw_ansi,
                body_plain,
                hlist_level_seen,
                now,
            ),
        )
        self.conn.commit()

    def get_help_topics_missing_body(self) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            """
            SELECT primary_keyword, min_level, aliases_json
            FROM help_topics
            WHERE body_plain IS NULL
            ORDER BY min_level ASC, primary_keyword ASC
            """
        ).fetchall()
        return [dict(r) for r in rows]

    def has_help_topic(self, keyword: str) -> bool:
        row = self.conn.execute(
            "SELECT 1 FROM help_topics WHERE LOWER(primary_keyword) = LOWER(?)",
            (keyword,),
        ).fetchone()
        return row is not None

    def has_help_topic_body(self, primary_keyword: str) -> bool:
        row = self.conn.execute(
            "SELECT 1 FROM help_topics WHERE primary_keyword = ? AND body_plain IS NOT NULL",
            (primary_keyword,),
        ).fetchone()
        return row is not None

    def upsert_skill(
        self, class_name: str, entry_type: str, level: int, name: str, adept_pct: int
    ) -> None:
        self.conn.execute(
            """
            INSERT INTO skills (class, type, level, name, adept_pct, updated_at)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(class, type, name) DO UPDATE SET
                level = excluded.level,
                adept_pct = excluded.adept_pct,
                updated_at = excluded.updated_at
            """,
            (class_name, entry_type, level, name, adept_pct, utc_now_iso()),
        )
        self.conn.commit()

    def character_has_skill(self, class_name: Optional[str], skill_name: str) -> bool:
        if not class_name:
            return False
        row = self.conn.execute(
            """
            SELECT 1 FROM skills
            WHERE LOWER(class) = LOWER(?) AND LOWER(name) = LOWER(?)
            """,
            (class_name, skill_name),
        ).fetchone()
        return row is not None

    def ensure_class_crawl_entry(self, class_name: str, class_index: Optional[int] = None) -> None:
        self.conn.execute(
            """
            INSERT INTO class_crawl_status (class_name, class_index, status, updated_at)
            VALUES (?, ?, 'pending', ?)
            ON CONFLICT(class_name) DO UPDATE SET
                class_index = COALESCE(excluded.class_index, class_crawl_status.class_index)
            """,
            (class_name, class_index, utc_now_iso()),
        )
        self.conn.commit()

    def set_class_crawl_status(
        self,
        class_name: str,
        status: str,
        refusal_message: Optional[str] = None,
        last_character_class: Optional[str] = None,
    ) -> None:
        self.conn.execute(
            """
            INSERT INTO class_crawl_status (
                class_name, status, refusal_message, attempts, last_character_class, updated_at
            ) VALUES (?, ?, ?, 1, ?, ?)
            ON CONFLICT(class_name) DO UPDATE SET
                status = excluded.status,
                refusal_message = excluded.refusal_message,
                attempts = class_crawl_status.attempts + 1,
                last_character_class = excluded.last_character_class,
                updated_at = excluded.updated_at
            """,
            (class_name, status, refusal_message, last_character_class, utc_now_iso()),
        )
        self.conn.commit()

    def get_classes_to_crawl(self, current_char_class: Optional[str]) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            """
            SELECT * FROM class_crawl_status
            WHERE status = 'pending'
               OR (status = 'refused_wrong_class' AND LOWER(class_name) = LOWER(COALESCE(?, '')))
            ORDER BY COALESCE(class_index, 999) ASC, class_name ASC
            """,
            (current_char_class,),
        ).fetchall()
        return [dict(r) for r in rows]

    def get_crawl_coverage(self, crawl_name: str) -> dict[str, Any]:
        row = self.conn.execute(
            "SELECT * FROM crawl_coverage WHERE crawl_name = ?", (crawl_name,)
        ).fetchone()
        if row:
            return dict(row)
        return {"crawl_name": crawl_name, "max_level_covered": -1, "status": "pending"}

    def set_crawl_coverage(
        self,
        crawl_name: str,
        status: str,
        max_level_covered: Optional[int] = None,
        notes: Optional[str] = None,
    ) -> None:
        now = utc_now_iso()
        prev = self.get_crawl_coverage(crawl_name)
        lvl = max_level_covered if max_level_covered is not None else prev.get("max_level_covered", -1)
        self.conn.execute(
            """
            INSERT INTO crawl_coverage (crawl_name, max_level_covered, status, last_run_at, notes)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(crawl_name) DO UPDATE SET
                max_level_covered = MAX(crawl_coverage.max_level_covered, excluded.max_level_covered),
                status = excluded.status,
                last_run_at = excluded.last_run_at,
                notes = COALESCE(excluded.notes, crawl_coverage.notes)
            """,
            (crawl_name, lvl, status, now, notes),
        )
        self.conn.commit()

    def save_command_capture(self, command: str, raw_ansi: str, plain_text: str) -> None:
        self.conn.execute(
            """
            INSERT INTO command_captures (command, raw_ansi, plain_text, captured_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(command) DO UPDATE SET
                raw_ansi = excluded.raw_ansi,
                plain_text = excluded.plain_text,
                captured_at = excluded.captured_at
            """,
            (command, raw_ansi, plain_text, utc_now_iso()),
        )
        self.conn.commit()

    def has_command_capture(self, command: str) -> bool:
        row = self.conn.execute(
            "SELECT 1 FROM command_captures WHERE command = ?", (command,)
        ).fetchone()
        return row is not None

    def upsert_area(
        self,
        name: str,
        raw_line: str,
        level_range: Optional[str] = None,
        avg_mob_level: Optional[int] = None,
        rec_min_level: Optional[int] = None,
        rec_max_level: Optional[int] = None,
        author: Optional[str] = None,
    ) -> None:
        self.conn.execute(
            """
            INSERT INTO areas (
                name, raw_line, level_range, avg_mob_level, rec_min_level, rec_max_level, author, captured_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(name) DO UPDATE SET
                raw_line = excluded.raw_line,
                level_range = COALESCE(excluded.level_range, areas.level_range),
                avg_mob_level = COALESCE(excluded.avg_mob_level, areas.avg_mob_level),
                rec_min_level = COALESCE(excluded.rec_min_level, areas.rec_min_level),
                rec_max_level = COALESCE(excluded.rec_max_level, areas.rec_max_level),
                author = COALESCE(excluded.author, areas.author),
                captured_at = excluded.captured_at
            """,
            (name, raw_line, level_range, avg_mob_level, rec_min_level, rec_max_level, author, utc_now_iso()),
        )
        self.conn.commit()

    def get_area(self, name: str) -> Optional[dict[str, Any]]:
        row = self.conn.execute("SELECT * FROM areas WHERE name = ?", (name,)).fetchone()
        return dict(row) if row else None

    def upsert_simple_entity(self, table: str, name: str, raw_line: str) -> None:
        if table not in ("deities", "quests", "clans"):
            raise ValueError(f"Unsupported entity table: {table}")
        self.conn.execute(
            f"""
            INSERT INTO {table} (name, raw_line, captured_at)
            VALUES (?, ?, ?)
            ON CONFLICT(name) DO UPDATE SET
                raw_line = excluded.raw_line,
                captured_at = excluded.captured_at
            """,
            (name, raw_line, utc_now_iso()),
        )
        self.conn.commit()

    def upsert_social_header(self, social_name: str) -> None:
        self.conn.execute(
            """
            INSERT INTO socials_headers (social_name, captured_at)
            VALUES (?, ?)
            ON CONFLICT(social_name) DO UPDATE SET captured_at = excluded.captured_at
            """,
            (social_name, utc_now_iso()),
        )
        self.conn.commit()

    def log_combat_event(
        self,
        event_type: str,
        message_plain: str,
        actor: Optional[str] = None,
        target: Optional[str] = None,
        verb: Optional[str] = None,
        room_vnum: Optional[int] = None,
    ) -> None:
        self.conn.execute(
            """
            INSERT INTO combat_events (ts, event_type, actor, target, verb, message_plain, room_vnum)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (utc_now_iso(), event_type, actor, target, verb, message_plain, room_vnum),
        )
        self.conn.commit()

    def set_kv(self, key: str, value: Any) -> None:
        self.conn.execute(
            """
            INSERT INTO bot_kv (key, value_json, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET
                value_json = excluded.value_json,
                updated_at = excluded.updated_at
            """,
            (key, json.dumps(value), utc_now_iso()),
        )
        self.conn.commit()

    def get_kv(self, key: str, default: Any = None) -> Any:
        row = self.conn.execute(
            "SELECT value_json FROM bot_kv WHERE key = ?", (key,)
        ).fetchone()
        if not row:
            return default
        return json.loads(row["value_json"])

    def get_table_counts_report(self) -> dict[str, int]:
        tables = (
            "help_topics",
            "skills",
            "class_crawl_status",
            "areas",
            "deities",
            "quests",
            "clans",
            "socials_headers",
            "rooms",
            "room_exits",
            "secret_discoveries",
            "race_class_allowed",
            "alignment_rules",
            "command_captures",
            "combat_events",
            "unknown_lines",
            "raw_logs",
        )
        counts: dict[str, int] = {}
        for t in tables:
            row = self.conn.execute(f"SELECT COUNT(*) AS c FROM {t}").fetchone()
            counts[t] = int(row["c"]) if row else 0
        row_bodies = self.conn.execute(
            "SELECT COUNT(*) AS c FROM help_topics WHERE body_plain IS NOT NULL"
        ).fetchone()
        counts["help_topics_with_body"] = int(row_bodies["c"]) if row_bodies else 0
        return counts
