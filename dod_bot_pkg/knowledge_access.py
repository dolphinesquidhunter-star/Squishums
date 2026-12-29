"""Read-only runtime access to the prebuilt Squishums knowledge index.

The builder populates the index offline. Runtime only searches the already-open
SQLite database; it never imports repository files, fetches remote data, or
modifies knowledge merely by querying it.
"""
from __future__ import annotations

import json
import re
import sqlite3
from typing import Any, Optional


_TOKEN_RE = re.compile(r"[A-Za-z0-9_'-]{2,}")


class KnowledgeRepository:
    """Provenance-aware FTS5 and curated-view access over the persistent DB."""

    def __init__(self, db: Any) -> None:
        self.db = db
        self.conn: sqlite3.Connection = db.conn
        self.available = self._has_schema()

    def _has_schema(self) -> bool:
        try:
            found = self.conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='squishums_search_documents'"
            ).fetchone()
            fts = self.conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='squishums_search_fts'"
            ).fetchone()
            return bool(found and fts)
        except sqlite3.Error:
            return False

    @staticmethod
    def _match_expression(query: str) -> str:
        terms = _TOKEN_RE.findall(str(query or "").strip().lower())
        # Bound complexity: FTS queries are assembled only from simple alphanumeric
        # tokens, never from caller-supplied operators, quotes, column names or syntax.
        terms = list(dict.fromkeys(terms))[:12]
        return " AND ".join(f'"{term.replace(chr(34), chr(34)*2)}"*' for term in terms)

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
        """Rank matching records while retaining provenance and applicability metadata."""
        if not self.available:
            return []
        expression = self._match_expression(query)
        if not expression:
            return []
        cap = max(1, min(int(limit), 30))
        clauses = ["squishums_search_fts MATCH ?"]
        args: list[Any] = [expression]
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
        args.append(cap)
        try:
            rows = self.conn.execute(sql, tuple(args)).fetchall()
        except sqlite3.Error:
            # Missing FTS5 support or malformed legacy DBs must not take down planning.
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
    ) -> dict[str, list[dict[str, Any]]]:
        """Return compact, advisory evidence buckets relevant to one planner cycle."""
        context: dict[str, list[dict[str, Any]]] = {
            "area": [], "target_mob": [], "class": []
        }
        if area:
            context["area"] = self.search(
                area, domain="world_topology", class_name=class_name,
                race=race, level=level, limit=3
            ) + self.search(area, domain="map_knowledge", limit=2)
        if target_mob:
            context["target_mob"] = self.search(
                target_mob, domain="historical_mobs", class_name=class_name,
                race=race, level=level, limit=4
            ) + self.search(target_mob, domain="combat_evidence", limit=2)
            # Keep any corroborating or contradictory mechanics discoverable too.
            context["target_mob"] += self.search(target_mob, domain="world_claims", limit=2)
        if class_name:
            context["class"] = self.search(
                class_name, domain="class_skills", class_name=class_name,
                race=race, level=level, limit=5
            ) + self.search(class_name, domain="help", limit=2)
        for key in context:
            context[key] = context[key][:8]
        return context

    def run_template(self, query_key: str, parameters: Optional[dict[str, Any]] = None) -> list[dict[str, Any]]:
        """Execute one builder-authored SELECT template with bound values only."""
        if not self.available:
            return []
        row = self.conn.execute(
            "SELECT sql_text FROM squishums_query_templates WHERE query_key=?",
            (str(query_key),),
        ).fetchone()
        if row is None:
            return []
        sql = str(row["sql_text"] or "").strip()
        # Template SQL is shipped with the database, not supplied by game output.
        # Fail closed on anything other than a single read-only SELECT statement.
        if not re.match(r"(?is)^SELECT\\b", sql) or ";" in sql:
            return []
        try:
            rows = self.conn.execute(sql, parameters or {}).fetchall()
        except (sqlite3.Error, TypeError, ValueError):
            return []
        return [dict(r) for r in rows]
