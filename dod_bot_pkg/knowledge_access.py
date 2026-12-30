"""Unified read-only runtime access to the pre-populated Squishums knowledge database.

All persistent knowledge (areas, VNUM-primary rooms, exits, mobs, items with preserved
seller/acquisition categories, class skills, help entries, quests, world intelligence,
repository map assets, and FTS5 search documents) resides inside the already-open local
SQLite database (`dod_master.db`).

Runtime consumers query this module without triggering file importers, remote Cartobot
fetches, or schema mutations. Historical Cartobot snapshots and archive telemetry remain
strictly advisory and clearly tagged with provenance (`cartobot_repository_snapshot` /
`cartobot_historical_archive`); live empirical observations always take precedence.
"""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from typing import Any, Optional

_TOKEN_RE = re.compile(r"[A-Za-z0-9_'-]{2,}")

VALID_SELLER_CATEGORIES: frozenset[str] = frozenset(
    {
        "npc_shop",
        "player_sold",
        "gangien_sold",
        "floor_found",
        "mob_dropped",
        "quest_reward",
        "unknown",
    }
)

_FORBIDDEN_SQL_KEYWORDS_RE = re.compile(
    r"\b(?:INSERT|UPDATE|DELETE|REPLACE|UPSERT|DROP|ALTER|CREATE|ATTACH|DETACH|"
    r"PRAGMA|VACUUM|REINDEX|ANALYZE|BEGIN|COMMIT|ROLLBACK|SAVEPOINT|RELEASE|"
    r"EXPLAIN|TRIGGER|TEMP|TEMPORARY)\b",
    re.IGNORECASE,
)


def classify_seller_category(
    how_obtained: Optional[str],
    *,
    source: Optional[str] = None,
    seller_name: Optional[str] = None,
) -> str:
    """Classify item seller/acquisition provenance without collapsing categories.

    Distinct categories preserved:
      - npc_shop
      - player_sold
      - gangien_sold
      - floor_found
      - mob_dropped
      - quest_reward
      - unknown
    """
    how_low = str(how_obtained or "").strip().lower()
    src_low = str(source or "").strip().lower()
    seller_low = str(seller_name or "").strip().lower()

    if how_low in VALID_SELLER_CATEGORIES:
        return how_low
    if "gangien" in how_low or "gangien" in seller_low or src_low == "gangien_sold":
        if "sold" in how_low or "sell" in how_low or src_low == "gangien_sold":
            return "gangien_sold"
    if (
        how_low == "player_sold"
        or "sold by player" in how_low
        or "player-sold" in how_low
        or "player sold" in how_low
        or "auction" in how_low
        or src_low == "player_sold"
    ):
        return "player_sold"
    if "quest" in how_low or "reward" in how_low or src_low == "quest_reward":
        return "quest_reward"
    if how_low.startswith("dropped by") or "mob_dropped" in how_low or "loot" in how_low:
        return "mob_dropped"
    if "lying about" in how_low or "floor" in how_low or "ground" in how_low:
        return "floor_found"
    if (
        how_low == "sold"
        or how_low.startswith("sold by ")
        or "npc_shop" in how_low
        or "shop" in how_low
        or src_low.startswith("shop:")
    ):
        return "npc_shop"
    return "unknown"


def _strip_sql_literals_and_identifiers(sql: str) -> tuple[bool, str]:
    """Scan SQL outside string literals/identifiers, rejecting comments, semicolons, or unclosed quotes."""
    if not isinstance(sql, str) or "\x00" in sql:
        return False, ""
    text = sql.strip()
    if not text:
        return False, ""

    out: list[str] = []
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        nxt = text[i + 1] if i + 1 < n else ""
        if ch == "'":
            i += 1
            closed = False
            while i < n:
                if text[i] == "'":
                    if i + 1 < n and text[i + 1] == "'":
                        i += 2
                        continue
                    closed = True
                    i += 1
                    break
                i += 1
            if not closed:
                return False, ""
            out.append(" '' ")
            continue
        if ch == '"':
            i += 1
            closed = False
            while i < n:
                if text[i] == '"':
                    if i + 1 < n and text[i + 1] == '"':
                        i += 2
                        continue
                    closed = True
                    i += 1
                    break
                i += 1
            if not closed:
                return False, ""
            out.append(" ident ")
            continue
        if ch == "[":
            # Reject bracketed non-standard quoting with comments/semicolons risk unless cleanly scanned
            end = text.find("]", i + 1)
            if end == -1:
                return False, ""
            out.append(" ident ")
            i = end + 1
            continue
        if ch == "`":
            end = text.find("`", i + 1)
            if end == -1:
                return False, ""
            out.append(" ident ")
            i = end + 1
            continue
        if ch == "-" and nxt == "-":
            return False, ""
        if ch == "/" and nxt == "*":
            return False, ""
        if ch == "*" and nxt == "/":
            return False, ""
        if ch == ";":
            return False, ""
        out.append(ch)
        i += 1

    return True, " ".join("".join(out).split())


def is_safe_readonly_select_sql(sql: str) -> bool:
    """Return True strictly for a single read-only SELECT (or read-only WITH ... SELECT) statement."""
    ok, stripped = _strip_sql_literals_and_identifiers(sql)
    if not ok or not stripped:
        return False
    if not re.match(r"^(?:SELECT|WITH)\b", stripped, re.IGNORECASE):
        return False
    if re.match(r"^WITH\b", stripped, re.IGNORECASE) and not re.search(r"\bSELECT\b", stripped, re.IGNORECASE):
        return False
    if _FORBIDDEN_SQL_KEYWORDS_RE.search(stripped):
        return False
    return True


def _int_or_none(value: Any) -> Optional[int]:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


class KnowledgeRepository:
    """Unified, provenance-aware read-only interface over the persistent local database."""

    def __init__(self, db: Any) -> None:
        self.db = db
        self.conn: sqlite3.Connection = db.conn

    @property
    def available(self) -> bool:
        return self._has_search_schema()

    def _table_exists(self, table_name: str) -> bool:
        try:
            row = self.conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                (str(table_name),),
            ).fetchone()
            return row is not None
        except sqlite3.Error:
            return False

    def _has_search_schema(self) -> bool:
        return self._table_exists("squishums_search_documents") and self._table_exists(
            "squishums_search_fts"
        )

    @staticmethod
    def _match_expression(query: str) -> str:
        terms = _TOKEN_RE.findall(str(query or "").strip().lower())
        terms = list(dict.fromkeys(terms))[:12]
        return " AND ".join(f'"{term.replace(chr(34), chr(34) * 2)}"*' for term in terms)

    @staticmethod
    def _safe_json(value: Any) -> dict[str, Any]:
        try:
            loaded = json.loads(value or "{}")
            return loaded if isinstance(loaded, dict) else {}
        except (TypeError, ValueError):
            return {}

    def search(
        self,
        query: str,
        *,
        domain: Optional[str] = None,
        class_name: Optional[str] = None,
        race: Optional[str] = None,
        level: Optional[int] = None,
        source_table: Optional[str] = None,
        limit: int = 8,
    ) -> list[dict[str, Any]]:
        """Rank matching records via FTS5 (with LIKE fallback) retaining provenance & applicability."""
        if not self._table_exists("squishums_search_documents"):
            return []
        cap = max(1, min(int(limit), 30))
        expression = self._match_expression(query)
        if not expression:
            return []

        clauses = []
        args: list[Any] = []
        use_fts = self._has_search_schema()
        if use_fts:
            clauses.append("squishums_search_fts MATCH ?")
            args.append(expression)
        else:
            tokens = _TOKEN_RE.findall(str(query or "").strip().lower())[:6]
            for tok in tokens:
                clauses.append("(LOWER(d.title) LIKE ? OR LOWER(d.body) LIKE ?)")
                like = f"%{tok}%"
                args.extend([like, like])

        if domain:
            clauses.append("d.domain = ?")
            args.append(str(domain))
        if source_table:
            clauses.append("d.source_table = ?")
            args.append(str(source_table))
        if class_name:
            clauses.append("(d.applicable_class IS NULL OR LOWER(d.applicable_class)=LOWER(?))")
            args.append(str(class_name))
        if race:
            clauses.append("(d.applicable_race IS NULL OR LOWER(d.applicable_race)=LOWER(?))")
            args.append(str(race))
        if level is not None:
            clauses.append("(d.min_level IS NULL OR d.min_level <= ?)")
            clauses.append("(d.max_level IS NULL OR d.max_level >= ?)")
            args.extend([int(level), int(level)])

        if use_fts:
            sql = (
                "SELECT d.doc_key,d.domain,d.source_table,d.source_record_id,d.title,d.body,"
                "d.provenance,d.confidence,d.verification_status,d.applicable_class,"
                "d.applicable_race,d.min_level,d.max_level,d.captured_at,d.metadata_json,"
                "bm25(squishums_search_fts) AS rank "
                "FROM squishums_search_fts "
                "JOIN squishums_search_documents d ON d.rowid=squishums_search_fts.rowid "
                "WHERE " + " AND ".join(clauses) +
                " ORDER BY rank ASC, d.doc_key ASC LIMIT ?"
            )
        else:
            sql = (
                "SELECT d.doc_key,d.domain,d.source_table,d.source_record_id,d.title,d.body,"
                "d.provenance,d.confidence,d.verification_status,d.applicable_class,"
                "d.applicable_race,d.min_level,d.max_level,d.captured_at,d.metadata_json,"
                "0.0 AS rank "
                "FROM squishums_search_documents d "
                "WHERE " + " AND ".join(clauses) +
                " ORDER BY d.confidence DESC, d.doc_key ASC LIMIT ?"
            )
        args.append(cap)
        try:
            rows = self.conn.execute(sql, tuple(args)).fetchall()
        except sqlite3.Error:
            return []
        return [
            {
                **dict(row),
                "metadata": self._safe_json(row["metadata_json"]),
                "body": str(row["body"] or "")[:2400],
            }
            for row in rows
        ]

    def decision_context(
        self,
        *,
        area: Optional[str] = None,
        target_mob: Optional[str] = None,
        class_name: Optional[str] = None,
        race: Optional[str] = None,
        level: Optional[int] = None,
        item_name: Optional[str] = None,
        quest_name: Optional[str] = None,
    ) -> dict[str, list[dict[str, Any]]]:
        """Return compact, provenance-labelled evidence buckets relevant to one decision cycle."""
        context: dict[str, list[dict[str, Any]]] = {
            "area": [],
            "target_mob": [],
            "class": [],
            "item": [],
            "quest": [],
        }
        if area:
            context["area"] = self.search(
                area,
                domain="world_topology",
                class_name=class_name,
                race=race,
                level=level,
                limit=3,
            ) + self.search(area, domain="map_knowledge", limit=2)
        if target_mob:
            context["target_mob"] = (
                # A higher historical kill-level is a warning to lower-level
                # characters, not a reason to hide the mob from their knowledge context.
                # Do not apply character-level applicability filters to historical mob priors.
                self.search(
                    target_mob,
                    domain="historical_mobs",
                    limit=4,
                )
                + self.search(target_mob, domain="combat_evidence", limit=2)
                + self.search(target_mob, domain="world_claims", limit=2)
            )
        if class_name:
            context["class"] = self.search(
                class_name,
                domain="class_skills",
                class_name=class_name,
                race=race,
                level=level,
                limit=5,
            ) + self.search(class_name, domain="help", limit=2)
        if item_name:
            context["item"] = self.search(
                item_name,
                domain="items",
                class_name=class_name,
                race=race,
                level=level,
                limit=4,
            )
        if quest_name:
            context["quest"] = self.search(
                quest_name,
                domain="quests",
                class_name=class_name,
                race=race,
                level=level,
                limit=4,
            )
        for key in context:
            context[key] = context[key][:8]
        return context

    def run_template(
        self, query_key: str, parameters: Optional[dict[str, Any]] = None
    ) -> list[dict[str, Any]]:
        """Execute one builder-authored SELECT template with strict read-only lexical + SQLite-authorizer guards."""
        if not self._table_exists("squishums_query_templates"):
            return []
        row = self.conn.execute(
            "SELECT sql_text FROM squishums_query_templates WHERE query_key=?",
            (str(query_key),),
        ).fetchone()
        if row is None:
            return []
        sql = str(row["sql_text"] or "").strip()
        if not is_safe_readonly_select_sql(sql):
            return []

        def _readonly_authorizer(
            action: int,
            arg1: Optional[str],
            _arg2: Optional[str],
            _dbname: Optional[str],
            _source: Optional[str],
        ) -> int:
            if action in (sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_FUNCTION):
                return sqlite3.SQLITE_OK
            if action == sqlite3.SQLITE_PRAGMA and str(arg1 or "").lower() == "data_version":
                return sqlite3.SQLITE_OK
            return sqlite3.SQLITE_DENY

        try:
            self.conn.set_authorizer(_readonly_authorizer)
            rows = self.conn.execute(sql, parameters or {}).fetchall()
            return [dict(r) for r in rows]
        except (sqlite3.Error, TypeError, ValueError):
            return []
        finally:
            try:
                self.conn.set_authorizer(None)
            except sqlite3.Error:
                pass

    def get_records(
        self,
        dataset: str,
        *,
        record_key: Optional[str] = None,
        limit: int = 5000,
    ) -> list[dict[str, Any]]:
        if not self._table_exists("cartobot_repository_records"):
            return []
        sql = (
            "SELECT dataset, record_key, source_path, source_url, record_json, snapshot_id "
            "FROM cartobot_repository_records WHERE dataset=?"
        )
        args: list[Any] = [str(dataset)]
        if record_key is not None:
            sql += " AND record_key=?"
            args.append(str(record_key))
        sql += " ORDER BY record_key LIMIT ?"
        args.append(max(1, min(int(limit), 20000)))
        result = []
        for row in self.conn.execute(sql, args).fetchall():
            result.append(
                {
                    "dataset": row["dataset"],
                    "record_key": row["record_key"],
                    "source_path": row["source_path"],
                    "source_url": row["source_url"],
                    "snapshot_id": row["snapshot_id"],
                    "record": self._safe_json(row["record_json"]),
                }
            )
        return result

    def list_map_assets(
        self,
        *,
        area_slug: Optional[str] = None,
        asset_type: Optional[str] = None,
        include_content: bool = False,
        limit: int = 1000,
    ) -> list[dict[str, Any]]:
        if not self._table_exists("cartobot_repository_map_assets"):
            return []
        sql = (
            "SELECT asset_path, asset_type, area_slug, source_url, panel, heading, "
            "content_sha256, byte_size, snapshot_id"
            + (", content" if include_content else "")
            + " FROM cartobot_repository_map_assets WHERE 1=1"
        )
        args: list[Any] = []
        if area_slug:
            sql += " AND area_slug=?"
            args.append(area_slug)
        if asset_type:
            sql += " AND asset_type=?"
            args.append(asset_type)
        sql += " ORDER BY asset_path LIMIT ?"
        args.append(max(1, min(int(limit), 5000)))
        return [
            {**dict(row), **({"content": bytes(row["content"])} if include_content else {})}
            for row in self.conn.execute(sql, args).fetchall()
        ]

    def list_repository_files(
        self,
        *,
        path_prefix: Optional[str] = None,
        category: Optional[str] = None,
        include_branch_refs: bool = True,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        """List source files/assets with immutable Git/content provenance and disposition."""
        if not self._table_exists("botbrain_repository_files"):
            return []
        clauses = ["1=1"]
        args: list[Any] = []
        if path_prefix:
            clauses.append("source_path LIKE ?")
            args.append(str(path_prefix).replace("%", r"\%").replace("_", r"\_") + "%")
        if category:
            clauses.append("category=?")
            args.append(str(category))
        if not include_branch_refs:
            clauses.append("source_path NOT LIKE '@gitref/%'")
        rows = self.conn.execute(
            "SELECT source_path,git_commit,git_blob_sha,content_sha256,byte_size,mime_type,"
            "category,disposition,disposition_reason,line_count,indexed_chunks,blob_sha256 "
            "FROM botbrain_repository_files WHERE " + " AND ".join(clauses) +
            " ORDER BY source_path LIMIT ?",
            (*args, max(1, min(int(limit), 5000))),
        ).fetchall()
        return [dict(row) for row in rows]

    def get_repository_file_bytes(self, source_path: str) -> Optional[dict[str, Any]]:
        """Return exact repository/archive bytes by provenance path; excluded files never return bytes."""
        if not self._table_exists("botbrain_repository_files") or not self._table_exists("botbrain_repository_blobs"):
            return None
        row = self.conn.execute(
            "SELECT f.source_path,f.content_sha256,f.byte_size,f.mime_type,f.category,"
            "f.disposition,f.git_commit,f.git_blob_sha,f.blob_sha256,b.content "
            "FROM botbrain_repository_files f LEFT JOIN botbrain_repository_blobs b "
            "ON b.content_sha256=f.blob_sha256 WHERE f.source_path=?",
            (str(source_path),),
        ).fetchone()
        if row is None or row["disposition"] == "excluded" or row["blob_sha256"] is None:
            return None
        if row["content"] is None:
            return None
        payload = bytes(row["content"])
        actual = hashlib.sha256(payload).hexdigest()
        expected = str(row["content_sha256"])
        if actual != expected or len(payload) != int(row["byte_size"]):
            raise ValueError(
                f"Repository asset integrity mismatch for {source_path}: "
                f"expected sha256={expected}, actual={actual}"
            )
        return {
            "source_path": row["source_path"], "content": payload,
            "content_sha256": actual, "byte_size": len(payload),
            "mime_type": row["mime_type"], "category": row["category"],
            "disposition": row["disposition"], "git_commit": row["git_commit"],
            "git_blob_sha": row["git_blob_sha"],
        }

    def list_database_binary_assets(
        self, *, source_table: Optional[str] = None, limit: int = 100
    ) -> list[dict[str, Any]]:
        """List byte-exact BLOB assets held in source database tables."""
        if not self._table_exists("botbrain_knowledge_binary_assets"):
            return []
        clauses = ["1=1"]
        args: list[Any] = []
        if source_table:
            clauses.append("source_table=?")
            args.append(str(source_table))
        args.append(max(1, min(int(limit), 5000)))
        rows = self.conn.execute(
            "SELECT source_table,source_key,source_column,content_sha256,byte_size,"
            "media_type,evidence_class,indexed_at_utc "
            "FROM botbrain_knowledge_binary_assets WHERE " + " AND ".join(clauses) +
            " ORDER BY source_table,source_key,source_column LIMIT ?",
            tuple(args),
        ).fetchall()
        return [dict(row) for row in rows]

    def get_database_binary_asset_bytes(
        self, source_table: str, source_key: str, source_column: str
    ) -> Optional[dict[str, Any]]:
        """Return an original DB BLOB only after exact SHA-256 and byte-length verification."""
        if not self._table_exists("botbrain_knowledge_binary_assets"):
            return None
        row = self.conn.execute(
            "SELECT source_table,source_key,source_column,content_sha256,byte_size,"
            "media_type,evidence_class,content FROM botbrain_knowledge_binary_assets "
            "WHERE source_table=? AND source_key=? AND source_column=?",
            (str(source_table),str(source_key),str(source_column)),
        ).fetchone()
        if row is None:
            return None
        payload = bytes(row["content"])
        actual = hashlib.sha256(payload).hexdigest()
        if actual != str(row["content_sha256"]) or len(payload) != int(row["byte_size"]):
            raise ValueError(
                f"Database asset integrity mismatch for {source_table}/{source_key}/{source_column}"
            )
        return {
            "source_table":row["source_table"],"source_key":row["source_key"],
            "source_column":row["source_column"],"content":payload,
            "content_sha256":actual,"byte_size":len(payload),
            "media_type":row["media_type"],"evidence_class":row["evidence_class"],
        }

    def get_historical_dashboard(self) -> Optional[dict[str, Any]]:
        payload = self.db.get_kv("cartobot_repository_dashboard")
        return payload if isinstance(payload, dict) else None

    def get_room_telemetry(
        self, *, vnums: Optional[set[int]] = None
    ) -> dict[int, dict[str, Any]]:
        """Return dated Cartobot room observations keyed by VNUM without rewriting local rooms."""
        if not self._table_exists("cartobot_repository_records"):
            return {}
        wanted = {int(v) for v in vnums} if vnums is not None else None
        rows = self.conn.execute(
            "SELECT dataset,record_json,source_path,source_url,snapshot_id "
            "FROM cartobot_repository_records "
            "WHERE dataset IN ('rooms','death_rooms','unexplored_exit_rooms')"
        ).fetchall()
        result: dict[int, dict[str, Any]] = {}
        for row in rows:
            payload = self._safe_json(row["record_json"])
            vnum = _int_or_none(payload.get("vnum"))
            if vnum is None or (wanted is not None and vnum not in wanted):
                continue
            entry = result.setdefault(
                vnum,
                {
                    "vnum": vnum,
                    "archive_death_room": False,
                    "archive_unexplored_exit_room": False,
                    "archive_visit_count": None,
                    "archive_source_flags": "",
                    "archive_name": None,
                    "archive_area": None,
                    "archive_exits": None,
                    "archive_source_url": None,
                    "archive_snapshot_id": None,
                    "archive_evidence": [],
                    "provenance": "cartobot_repository_snapshot",
                    "snapshot_date": "2026-12-28",
                    "verification_status": "historical_unverified_not_live_room_state",
                },
            )
            dataset = str(row["dataset"])
            entry["archive_evidence"].append({
                "dataset": dataset,
                "source_path": row["source_path"],
                "source_url": row["source_url"] or payload.get("source_url"),
                "snapshot_id": row["snapshot_id"],
            })
            if dataset == "death_rooms":
                entry["archive_death_room"] = True
            elif dataset == "unexplored_exit_rooms":
                entry["archive_unexplored_exit_room"] = True
            elif dataset == "rooms":
                visits = _int_or_none(payload.get("visits"))
                entry["archive_visit_count"] = max(0, visits or 0)
                entry["archive_source_flags"] = str(payload.get("flags") or "")
                entry["archive_name"] = payload.get("name")
                entry["archive_area"] = payload.get("area")
                entry["archive_exits"] = payload.get("exits")
                entry["archive_source_url"] = row["source_url"] or payload.get("source_url")
                entry["archive_snapshot_id"] = row["snapshot_id"]
        return result

    def get_exit_observations(
        self,
        *,
        from_vnum: Optional[int] = None,
        direction: Optional[str] = None,
        snapshot_id: Optional[str] = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """Return snapshot-scoped exits as historical evidence, never live route authority."""
        cap = max(1, min(int(limit), 500))
        if self._table_exists("cartobot_repository_exit_observations"):
            clauses = ["1=1"]
            args: list[Any] = []
            if from_vnum is not None:
                clauses.append("from_vnum=?")
                args.append(int(from_vnum))
            if direction:
                clauses.append("LOWER(direction)=LOWER(?)")
                args.append(str(direction))
            if snapshot_id:
                clauses.append("snapshot_id=?")
                args.append(str(snapshot_id))
            args.append(cap)
            rows = self.conn.execute(
                "SELECT snapshot_id,source_exit_id,from_vnum,direction,to_vnum,is_locked,"
                "is_incomplete,raw_token,conflict_status,local_verified,last_verified_ts "
                "FROM cartobot_repository_exit_observations WHERE " + " AND ".join(clauses) +
                " ORDER BY from_vnum,direction,source_exit_id LIMIT ?",
                tuple(args),
            ).fetchall()
            if rows:
                return [{
                    **dict(row),
                    "provenance": "cartobot_repository_snapshot",
                    "verification_status": "historical_unverified_not_route_authority",
                    "is_live_verified": False,
                } for row in rows]

        # Older repository imports kept the same exit tokens in the immutable room
        # records but did not create a separate per-exit snapshot table. Parse those
        # exact strings as a read-only fallback so the observations remain usable.
        if not self._table_exists("cartobot_repository_records"):
            return []
        clauses = ["dataset='rooms'"]
        args = []
        if snapshot_id:
            clauses.append("snapshot_id=?")
            args.append(str(snapshot_id))
        source_rows = self.conn.execute(
            "SELECT source_path,source_url,snapshot_id,record_key,record_json "
            "FROM cartobot_repository_records WHERE " + " AND ".join(clauses) +
            " ORDER BY record_key",
            tuple(args),
        ).fetchall()
        results: list[dict[str, Any]] = []
        token_re = re.compile(r"([a-z][a-z ]*?)\s*(?:→|->|\s)\s*#?(\d+)(?:\b|$)", re.IGNORECASE)
        for source in source_rows:
            payload = self._safe_json(source["record_json"])
            vnum = _int_or_none(payload.get("vnum"))
            if vnum is None or (from_vnum is not None and vnum != int(from_vnum)):
                continue
            raw = str(payload.get("exits") or "")
            for token in re.split(r"[,;]\s*", raw):
                match = token_re.fullmatch(token.strip())
                if not match:
                    continue
                dir_name = re.sub(r"\s+", " ", match.group(1).strip())
                to_vnum = _int_or_none(match.group(2))
                if not dir_name or to_vnum is None:
                    continue
                if direction and dir_name.lower() != str(direction).lower():
                    continue
                results.append({
                    "snapshot_id": source["snapshot_id"],
                    "source_exit_id": None,
                    "from_vnum": vnum,
                    "direction": dir_name,
                    "to_vnum": to_vnum,
                    "is_locked": False,
                    "is_incomplete": False,
                    "raw_token": token,
                    "conflict_status": "unverified_archive_observation",
                    "local_verified": False,
                    "last_verified_ts": None,
                    "source_path": source["source_path"],
                    "source_url": source["source_url"] or payload.get("source_url"),
                    "provenance": "cartobot_repository_snapshot",
                    "verification_status": "historical_unverified_not_route_authority",
                    "is_live_verified": False,
                })
                if len(results) >= cap:
                    return results
        return results

    def get_mob_prior(self, mob_name: str) -> Optional[dict[str, Any]]:
        """Return an unambiguous exact-line or exact-keyword historical mob prior."""
        raw = re.sub(r"^\s*(?:a|an|the)\s+", "", str(mob_name or ""), flags=re.IGNORECASE).strip()
        wanted = re.sub(r"[^a-z0-9]+", " ", raw.lower()).strip()
        if not wanted or not self._table_exists("cartobot_mobs"):
            return None
        rows = self.conn.execute(
            "SELECT mob_line, keyword, kill_level, wins, flees, deaths, notes, snapshot_id "
            "FROM cartobot_mobs"
        ).fetchall()
        exact_line_matches: list[dict[str, Any]] = []
        keyword_matches: list[dict[str, Any]] = []
        for row in rows:
            keyword = re.sub(r"[^a-z0-9]+", " ", str(row["keyword"] or "").lower()).strip()
            line = str(row["mob_line"] or "")
            line_name = re.sub(r"^\s*(?:a|an|the)\s+", "", line, flags=re.IGNORECASE)
            line_name = re.sub(r"\s+(?:is|are)\s+here\.?\s*$", "", line_name, flags=re.IGNORECASE)
            normalized_line = re.sub(r"[^a-z0-9]+", " ", line_name.lower()).strip()
            record = dict(row)
            if normalized_line == wanted:
                exact_line_matches.append(record)
            elif keyword and keyword == wanted:
                keyword_matches.append(record)
        matches = (
            exact_line_matches
            if len(exact_line_matches) == 1
            else (keyword_matches if not exact_line_matches and len(keyword_matches) == 1 else [])
        )
        if len(matches) != 1:
            return None
        return {
            **matches[0],
            "provenance": "cartobot_historical_archive",
            "is_live_verified": False,
        }

    def get_item_sources(
        self,
        item_name: str,
        *,
        seller_category: Optional[str] = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """Query archived item acquisition sources, adapting to old/new category columns."""
        if not self._table_exists("cartobot_items"):
            return []
        columns = {
            str(row["name"]) for row in self.conn.execute("PRAGMA table_info(cartobot_items)")
        }
        seller_select = "seller_category" if "seller_category" in columns else "NULL AS seller_category"
        clauses = ["LOWER(item_name) LIKE LOWER(?)"]
        args: list[Any] = [f"%{str(item_name or '').strip()}%"]
        if seller_category and "seller_category" in columns:
            clauses.append("seller_category = ?")
            args.append(str(seller_category))
        args.append(max(1, min(int(limit), 500)))
        rows = self.conn.execute(
            "SELECT item_key,item_name,how_obtained," + seller_select + ",mob_source,"
            "area_name,room_vnum,room_title,price_text,price_copper,loot_count,"
            "identified_text,snapshot_id FROM cartobot_items WHERE "
            + " AND ".join(clauses)
            + " ORDER BY item_name ASC LIMIT ?",
            tuple(args),
        ).fetchall()
        result = []
        for row in rows:
            item = dict(row)
            if not item.get("seller_category"):
                item["seller_category"] = classify_seller_category(
                    item.get("how_obtained"), seller_name=item.get("mob_source")
                )
            if seller_category and item["seller_category"] != str(seller_category):
                continue
            result.append({
                **item,
                "provenance": "cartobot_historical_archive",
                "equip_eligible": False,
                "verification_status": "unverified_requires_live_identification",
            })
        return result[:max(1, min(int(limit), 500))]

    def get_status(self) -> dict[str, Any]:
        """Return actual imported/indexed coverage, not just schema-presence readiness."""
        ledger = self.db.get_kv("cartobot_repository_archive_ledger")
        archive = ledger if isinstance(ledger, dict) else {}
        assets = (
            self.conn.execute(
                "SELECT asset_type, COUNT(*) AS n, COALESCE(SUM(byte_size), 0) AS bytes, "
                "COUNT(DISTINCT content_sha256) AS unique_hashes "
                "FROM cartobot_repository_map_assets GROUP BY asset_type"
            ).fetchall()
            if self._table_exists("cartobot_repository_map_assets")
            else []
        )
        dashboard = self.db.get_kv("cartobot_repository_dashboard")
        dashboard = dashboard if isinstance(dashboard, dict) else {}
        status: dict[str, Any] = {
            "status": "ready" if archive else "not_imported",
            "dashboard_available": bool(dashboard),
            "dashboard_summary": dashboard,
            "dashboard_verification_status": (
                "historical_snapshot_not_current_player_state" if dashboard else None
            ),
            "archive_imported": bool(archive),
            "source_files": int(archive.get("source_files") or 0),
            "source_units": int(archive.get("source_units") or 0),
            "map_assets": int(archive.get("map_assets") or 0),
            "map_assets_by_type": {str(row["asset_type"]): int(row["n"]) for row in assets},
            "map_asset_bytes": sum(int(row["bytes"] or 0) for row in assets),
            "map_asset_unique_hashes": sum(int(row["unique_hashes"] or 0) for row in assets),
            "domain_search_documents": (
                int(self.conn.execute("SELECT COUNT(*) FROM squishums_search_documents").fetchone()[0])
                if self._table_exists("squishums_search_documents") else 0
            ),
            "domain_search_fts_rows": (
                int(self.conn.execute("SELECT COUNT(*) FROM squishums_search_fts").fetchone()[0])
                if self._table_exists("squishums_search_fts") else 0
            ),
        }
        if self._table_exists("botbrain_knowledge_index_manifest"):
            row = self.conn.execute(
                "SELECT COUNT(*),COALESCE(SUM(source_rows),0),"
                "COALESCE(SUM(indexed_rows),0),COALESCE(SUM(empty_or_nontext_rows),0),"
                "COALESCE(SUM(binary_asset_values),0) "
                "FROM botbrain_knowledge_index_manifest"
            ).fetchone()
            status["database_index"] = {
                "tables": int(row[0]), "source_rows": int(row[1]),
                "indexed_rows": int(row[2]), "empty_or_nontext_rows": int(row[3]),
                "binary_asset_values": (
                    int(row[4]) if len(row) > 4 else 0
                ),
                "binary_asset_blobs": (
                    int(self.conn.execute(
                        "SELECT COUNT(*) FROM botbrain_knowledge_binary_assets"
                    ).fetchone()[0])
                    if self._table_exists("botbrain_knowledge_binary_assets") else 0
                ),
                "accounted_rows": int(row[2]) + int(row[3]),
                "complete": int(row[1]) == int(row[2]) + int(row[3]),
            }
        else:
            status["database_index"] = {
                "tables": 0, "source_rows": 0, "indexed_rows": 0,
                "empty_or_nontext_rows": 0, "accounted_rows": 0, "complete": False,
            }
        if self._table_exists("botbrain_repository_index_state"):
            row = self.conn.execute(
                "SELECT git_commit,tracked_files,indexed_text_files,indexed_binary_files,"
                "excluded_files,text_chunks,archive_entries,indexed_at_utc "
                "FROM botbrain_repository_index_state WHERE singleton=1"
            ).fetchone()
            if row:
                status["repository_index"] = {
                    "git_commit": row[0], "tracked_files": int(row[1]),
                    "indexed_text_files": int(row[2]), "indexed_binary_files": int(row[3]),
                    "excluded_files": int(row[4]), "text_chunks": int(row[5]),
                    "archive_entries": int(row[6]), "indexed_at_utc": row[7],
                    "complete": int(row[1]) == (
                        int(row[2]) + int(row[3]) + int(row[4])
                    ),
                }
        if self._table_exists("botbrain_repository_ref_state"):
            refs = self.conn.execute(
                "SELECT ref_name,git_commit,tracked_files,indexed_text_files,"
                "indexed_binary_files,excluded_files,text_chunks,archive_entries "
                "FROM botbrain_repository_ref_state ORDER BY ref_name"
            ).fetchall()
            status["repository_refs"] = [{
                "ref_name": row[0], "git_commit": row[1], "tracked_files": int(row[2]),
                "indexed_text_files": int(row[3]), "indexed_binary_files": int(row[4]),
                "excluded_files": int(row[5]), "text_chunks": int(row[6]),
                "archive_entries": int(row[7]),
                "complete": int(row[2]) == int(row[3]) + int(row[4]) + int(row[5]),
            } for row in refs]
        else:
            status["repository_refs"] = []
        return {**status, **archive}


# Single-source module helpers delegating directly to KnowledgeRepository
def get_repository_knowledge_status(db: Any) -> dict[str, Any]:
    return KnowledgeRepository(db).get_status()


def get_repository_records(
    db: Any,
    dataset: str,
    *,
    record_key: Optional[str] = None,
    limit: int = 5000,
) -> list[dict[str, Any]]:
    return KnowledgeRepository(db).get_records(dataset, record_key=record_key, limit=limit)


def list_repository_map_assets(
    db: Any,
    *,
    area_slug: Optional[str] = None,
    asset_type: Optional[str] = None,
    include_content: bool = False,
    limit: int = 1000,
) -> list[dict[str, Any]]:
    return KnowledgeRepository(db).list_map_assets(
        area_slug=area_slug, asset_type=asset_type, include_content=include_content, limit=limit
    )


def get_historical_dashboard_snapshot(db: Any) -> Optional[dict[str, Any]]:
    return KnowledgeRepository(db).get_historical_dashboard()


def get_repository_room_telemetry(
    db: Any,
    *,
    vnums: Optional[set[int]] = None,
) -> dict[int, dict[str, Any]]:
    return KnowledgeRepository(db).get_room_telemetry(vnums=vnums)


def get_repository_mob_prior(db: Any, mob_name: str) -> Optional[dict[str, Any]]:
    return KnowledgeRepository(db).get_mob_prior(mob_name)
