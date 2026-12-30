"""Read-only, provenance-aware queries over isolated Issue #2 capture records.

The Cartobot snapshot is deliberately labelled historical and unreconciled. This
adapter never imports data, mutates knowledge, opens network connections or sends
game commands. It can be attached to the existing BotDatabase connection.
"""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from collections import deque
from pathlib import Path
from typing import Any, Optional
from urllib.parse import quote


class PersistentKnowledgeStore:
    """Read-only access to versioned Cartobot records, assets and operational tables."""

    def __init__(self, db_or_connection: Any) -> None:
        self.db = db_or_connection if hasattr(db_or_connection, "conn") else None
        self.path: Optional[Path] = None
        self._owns_connection = False
        if self.db is not None:
            self.conn: sqlite3.Connection = self.db.conn
        elif isinstance(db_or_connection, (str, Path)):
            self.path = Path(db_or_connection).expanduser().resolve()
            if not self.path.is_file():
                raise FileNotFoundError(
                    f"Configured persistent knowledge sidecar does not exist: {self.path}"
                )
            uri_path = quote(self.path.as_posix(), safe="/:")
            self.conn = sqlite3.connect(
                f"file:{uri_path}?mode=ro", uri=True, timeout=10.0
            )
            self.conn.row_factory = sqlite3.Row
            self.conn.execute("PRAGMA query_only=ON")
            self._owns_connection = True
        else:
            self.conn = db_or_connection
        # Knowledge availability is defined by the whole operational corpus, not only
        # the optional Cartobot capture tables.
        self.available = any(self._table_exists(name) for name in (
            "issue2_cartobot_records", "knowledge_claims", "world_knowledge_entries",
            "help_topics", "skills", "quest_catalog", "rooms", "raw_logs",
        ))
        self._sources = self._load_sources()
        self.full_text_index_available = self._table_exists("botbrain_knowledge_fts")
        self.repository_index_available = self._table_exists("botbrain_repository_fts")

    def close(self) -> None:
        """Close only a file-backed read-only sidecar, not a shared BotDatabase."""
        if self._owns_connection:
            self.conn.close()
            self._owns_connection = False

    def _columns(self, table: str) -> set[str]:
        if not self._table_exists(table):
            return set()
        return {
            str(row[1])
            for row in self.conn.execute(f'PRAGMA table_info("{table}")').fetchall()
        }

    def _table_exists(self, table: str) -> bool:
        try:
            return self.conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
            ).fetchone() is not None
        except sqlite3.Error:
            return False

    def _load_sources(self) -> dict[str, dict[str, Any]]:
        result: dict[str, dict[str, Any]] = {}
        if not self._table_exists("issue2_ingestion_sources"):
            return result
        for row in self.conn.execute(
            "SELECT source_kind,source_path,source_sha256,source_bytes,source_commit,source_snapshot_sha256 "
            "FROM issue2_ingestion_sources"
        ):
            result[str(row["source_kind"])] = dict(row)
        return result

    @property
    def provenance(self) -> dict[str, Any]:
        capture = self._sources.get("cartobot_snapshot_database", {})
        base = self._sources.get("operational_base_database", {})
        return {
            "adapter": "PersistentKnowledgeStore",
            "available": self.available,
            "capture_source_sha256": capture.get("source_sha256"),
            "capture_source_commit": capture.get("source_commit"),
            "snapshot_sha256": capture.get("source_snapshot_sha256"),
            "operational_base_sha256": base.get("source_sha256"),
            "evidence_class": "historical_documented_unreconciled",
            "verification_status": "not_live_verified",
        }

    @staticmethod
    def _normal(value: Any) -> str:
        return re.sub(r"[^a-z0-9]+", " ", str(value or "").lower()).strip()

    @staticmethod
    def _loads(value: Any) -> dict[str, Any]:
        try:
            v = json.loads(value or "{}")
            return v if isinstance(v, dict) else {}
        except (TypeError, ValueError):
            return {}

    def _records(
        self, dataset: str, *, query: Optional[str] = None,
        area: Optional[str] = None, room_vnum: Optional[int] = None,
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        if not self.available:
            return []
        where = ["dataset=?"]
        args: list[Any] = [dataset]
        if area:
            where.append("LOWER(COALESCE(area_name,'')) LIKE ?")
            args.append(f"%{area.lower()}%")
        if room_vnum is not None:
            where.append("room_vnum=?")
            args.append(int(room_vnum))
        if query:
            where.append("(LOWER(COALESCE(entity_name,'')) LIKE ? OR LOWER(payload_json) LIKE ?)")
            q = f"%{query.lower()}%"
            args.extend([q, q])
        rows = self.conn.execute(
            "SELECT record_id,dataset,source_table,source_record_key,record_sha256,"
            "area_name,room_vnum,entity_name,payload_json FROM issue2_cartobot_records "
            "WHERE " + " AND ".join(where) + " ORDER BY record_id LIMIT ?",
            (*args, max(1, min(int(limit), 100))),
        ).fetchall()
        return [
            {
                "record_id": int(r["record_id"]), "dataset": r["dataset"],
                "source_table": r["source_table"], "source_record_key": r["source_record_key"],
                "record_sha256": r["record_sha256"], "area_name": r["area_name"],
                "room_vnum": r["room_vnum"], "entity_name": r["entity_name"],
                "payload": self._loads(r["payload_json"]), **self.provenance,
            }
            for r in rows
        ]

    def search_areas(self, query: str = "", limit: int = 20) -> list[dict[str, Any]]:
        return self._records("cartobot_areas", query=query or None, limit=limit)

    def get_area(self, area: str) -> Optional[dict[str, Any]]:
        rows = self._records("cartobot_areas", query=area, limit=10)
        exact = [r for r in rows if self._normal(r["payload"].get("area")) == self._normal(area)]
        return (exact or rows or [None])[0]

    def get_room(self, vnum: int) -> Optional[dict[str, Any]]:
        rows = self._records("cartobot_rooms", room_vnum=int(vnum), limit=1)
        return rows[0] if rows else None

    def search_rooms(self, query: str = "", *, area: Optional[str] = None, limit: int = 20) -> list[dict[str, Any]]:
        return self._records("cartobot_rooms", query=query or None, area=area, limit=limit)

    def search_mobs(self, query: str, limit: int = 20) -> list[dict[str, Any]]:
        return self._records("cartobot_mobs", query=query, limit=limit)

    def search_items(self, query: str, *, area: Optional[str] = None, limit: int = 20) -> list[dict[str, Any]]:
        return self._records("cartobot_items", query=query, area=area, limit=limit)

    def search_drops(self, mob_name: str, limit: int = 20) -> list[dict[str, Any]]:
        if not self._table_exists("mob_drops"):
            return []
        rows = self.conn.execute(
            "SELECT mob_name,item_name,drop_count,last_seen FROM mob_drops "
            "WHERE LOWER(mob_name) LIKE ? ORDER BY CAST(drop_count AS INTEGER) DESC LIMIT ?",
            (f"%{mob_name.lower()}%", max(1, min(int(limit), 100))),
        ).fetchall()
        return [{**dict(r), "source_table": "mob_drops",
                 "evidence_class": "historical_operational_observation",
                 "verification_status": "not_live_verified"} for r in rows]

    def search_shops(self, query: str = "", limit: int = 20) -> dict[str, Any]:
        shop_cols = self._columns("shops")
        item_cols = self._columns("shop_items")
        if not {"shop_key", "shopkeeper", "area"}.issubset(shop_cols) or not {
            "shop_key", "item_name"
        }.issubset(item_cols):
            return {
                "available": False, "shops": [], "shop_items": [],
                "reason": "required shop schema absent from accessible operational DB snapshot",
            }
        q = f"%{query.lower()}%"
        shops = self.conn.execute(
            "SELECT * FROM shops WHERE LOWER(COALESCE(shopkeeper,'')) LIKE ? "
            "OR LOWER(COALESCE(area,'')) LIKE ? LIMIT ?",
            (q, q, max(1, min(int(limit), 100))),
        ).fetchall()
        if shops:
            keys = [r["shop_key"] for r in shops]
            slots = ",".join("?" for _ in keys)
            items = self.conn.execute(
                f"SELECT * FROM shop_items WHERE shop_key IN ({slots})", keys
            ).fetchall()
        else:
            items = []
        counts = {
            "shops": int(self.conn.execute("SELECT COUNT(*) FROM shops").fetchone()[0]),
            "shop_items": int(self.conn.execute("SELECT COUNT(*) FROM shop_items").fetchone()[0]),
        }
        return {
            "available": True, "shops": [dict(r) for r in shops],
            "shop_items": [dict(r) for r in items],
            "populated": bool(shops or items),
            "source_table_counts": counts,
            "evidence_class": "accessible_operational_db_snapshot",
            "verification_status": "documented_not_live_verified",
        }

    def search_prices(self, query: str = "", limit: int = 30) -> list[dict[str, Any]]:
        """Return recorded shop prices only; an empty result is not a zero-price quote."""
        columns = self._columns("shop_items")
        if not {"shop_key", "item_name", "price"}.issubset(columns):
            return []
        shop_columns = self._columns("shops")
        join = " LEFT JOIN shops s ON s.shop_key=si.shop_key" if "shop_key" in shop_columns else ""
        extra = ""
        if join and {"shopkeeper", "area", "room_vnum"}.issubset(shop_columns):
            extra = ",s.shopkeeper,s.area,s.room_vnum"
        rows = self.conn.execute(
            "SELECT si.*" + extra + " FROM shop_items si" + join
            + " WHERE LOWER(si.item_name) LIKE ? "
            "ORDER BY CAST(si.price AS INTEGER),si.item_name LIMIT ?",
            (f"%{query.lower()}%", max(1, min(int(limit), 100))),
        ).fetchall()
        return [
            {**dict(row), "source_table": "shop_items",
             "evidence_class": "observed_shop_listing",
             "verification_status": "documented_not_live_verified"}
            for row in rows
        ]

    def search_help_topics(self, query: str, limit: int = 12) -> list[dict[str, Any]]:
        if not self._table_exists("help_topics"):
            return []
        q = f"%{query.lower()}%"
        rows = self.conn.execute(
            "SELECT primary_keyword,min_level,aliases_json,body_plain,captured_at FROM help_topics "
            "WHERE LOWER(primary_keyword) LIKE ? OR LOWER(COALESCE(body_plain,'')) LIKE ? "
            "ORDER BY primary_keyword LIMIT ?", (q, q, max(1, min(int(limit), 100)))
        ).fetchall()
        return [{**dict(r), "source_table": "help_topics",
                 "evidence_class": "captured_help",
                 "verification_status": "documented_not_live_verified"} for r in rows]

    def search_skills(self, query: str, *, class_name: Optional[str] = None, limit: int = 30) -> list[dict[str, Any]]:
        if not self._table_exists("skills"):
            return []
        clauses = ["LOWER(name) LIKE ?"]
        args: list[Any] = [f"%{query.lower()}%"]
        if class_name:
            clauses.append("LOWER(class) LIKE ?")
            args.append(f"%{class_name.lower()}%")
        rows = self.conn.execute(
            "SELECT class,type,level,name,adept_pct,updated_at FROM skills WHERE "
            + " AND ".join(clauses) + " ORDER BY class,CAST(level AS INTEGER),name LIMIT ?",
            (*args, max(1, min(int(limit), 100))),
        ).fetchall()
        return [{**dict(r), "source_table": "skills",
                 "evidence_class": "historical_skill_catalogue",
                 "verification_status": "documented_not_live_verified"} for r in rows]

    def search_spells(
        self, query: str = "", *, class_name: Optional[str] = None, limit: int = 20
    ) -> dict[str, Any]:
        skills = self.search_skills(query, class_name=class_name, limit=limit)
        spells = [row for row in skills if "spell" in str(row.get("type") or "").lower()]
        return {
            "spells": spells,
            "other_skills": [row for row in skills if row not in spells],
            "help_topics": self.search_help_topics(query or class_name or "spell", limit=limit),
            "class_name": class_name,
            "evidence_class": "historical_skill_catalogue_and_captured_help",
            "verification_status": "documented_not_live_verified",
        }

    def search_classes(self, query: str = "", limit: int = 20) -> dict[str, Any]:
        if "class" not in self._columns("skills"):
            return {"classes": [], "skills": [], "coverage": {"skills_rows": None}}
        names = self.conn.execute(
            "SELECT DISTINCT class FROM skills WHERE LOWER(class) LIKE ? "
            "ORDER BY class LIMIT ?",
            (f"%{query.lower()}%", max(1, min(int(limit), 100))),
        ).fetchall()
        classes = [str(row[0]) for row in names]
        skills = []
        if classes:
            placeholders = ",".join("?" for _ in classes)
            skills = [
                dict(row) for row in self.conn.execute(
                    f"SELECT class,type,level,name,adept_pct,updated_at FROM skills "
                    f"WHERE class IN ({placeholders}) "
                    "ORDER BY class,CAST(level AS INTEGER),name",
                    classes,
                ).fetchall()
            ]
        count = int(self.conn.execute("SELECT COUNT(*) FROM skills").fetchone()[0])
        return {
            "classes": classes, "skills": skills,
            "coverage": {"skills_rows": count, "classes_returned": len(classes)},
            "evidence_class": "historical_skill_catalogue",
            "verification_status": "documented_not_live_verified",
        }

    def search_quests(self, query: str, limit: int = 20) -> list[dict[str, Any]]:
        if not self._table_exists("quest_catalog"):
            return []
        q = f"%{query.lower()}%"
        rows = self.conn.execute(
            "SELECT * FROM quest_catalog WHERE LOWER(title) LIKE ? OR LOWER(keyword) LIKE ? "
            "OR LOWER(COALESCE(story_text,'')) LIKE ? ORDER BY title LIMIT ?",
            (q, q, q, max(1, min(int(limit), 100))),
        ).fetchall()
        return [{**dict(r), "source_table": "quest_catalog",
                 "evidence_class": "documented_quest_reference",
                 "verification_status": "documented_not_live_verified"} for r in rows]

    def search_trainers(self, query: str = "", limit: int = 20) -> dict[str, Any]:
        q = f"%{query.lower()}%"
        givers = []
        if self._table_exists("quest_givers"):
            givers = [dict(r) for r in self.conn.execute(
                "SELECT * FROM quest_givers WHERE LOWER(mob_name) LIKE ? "
                "OR LOWER(COALESCE(trigger_text,'')) LIKE ? LIMIT ?",
                (q, q, max(1, min(int(limit), 100))),
            )]
        npcs = []
        if self._table_exists("npc_instructions"):
            npcs = [dict(r) for r in self.conn.execute(
                "SELECT * FROM npc_instructions WHERE LOWER(npc) LIKE ? "
                "OR LOWER(text) LIKE ? OR LOWER(context) LIKE ? LIMIT ?",
                (q, q, q, max(1, min(int(limit), 100))),
            )]
        return {
            "quest_givers": givers, "npc_instructions": npcs,
            "coverage": {
                "quest_givers_rows": int(self.conn.execute("SELECT COUNT(*) FROM quest_givers").fetchone()[0]) if self._table_exists("quest_givers") else None,
                "npc_instructions_rows": int(self.conn.execute("SELECT COUNT(*) FROM npc_instructions").fetchone()[0]) if self._table_exists("npc_instructions") else None,
            },
            "verification_status": "documented_not_live_verified",
        }

    def get_map_assets(self, *, area: Optional[str] = None, room_vnum: Optional[int] = None, limit: int = 100) -> list[dict[str, Any]]:
        if not self._table_exists("issue2_cartobot_assets"):
            return []
        clauses = []
        args: list[Any] = []
        if area:
            clauses.append("(LOWER(COALESCE(area_name,'')) LIKE ? OR LOWER(COALESCE(area_slug,'')) LIKE ?)")
            args.extend([f"%{area.lower()}%", f"%{area.lower()}%"])
        if room_vnum is not None:
            clauses.append("room_vnum=?")
            args.append(int(room_vnum))
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        rows = self.conn.execute(
            "SELECT asset_id,source_path,source_sha256,byte_size,media_type,asset_format,width,height,"
            "area_slug,area_name,room_vnum,location_status,metadata_json,source_commit "
            "FROM issue2_cartobot_assets" + where + " ORDER BY source_path LIMIT ?",
            (*args, max(1, min(int(limit), 500))),
        ).fetchall()
        out = []
        for row in rows:
            item = dict(row)
            item["metadata"] = self._loads(item.pop("metadata_json", None))
            item.update(self.provenance)
            out.append(item)
        return out

    def get_asset(self, asset_id: str) -> Optional[dict[str, Any]]:
        if not self._table_exists("issue2_cartobot_assets"):
            return None
        row = self.conn.execute("SELECT * FROM issue2_cartobot_assets WHERE asset_id=?", (str(asset_id),)).fetchone()
        if row is None:
            return None
        item = dict(row)
        blob = bytes(item.pop("content"))
        actual = hashlib.sha256(blob).hexdigest()
        if actual != item["source_sha256"] or len(blob) != int(item["byte_size"]):
            raise ValueError(f"Stored asset integrity failure for {asset_id}")
        item["content"] = blob
        item["retrieved_sha256"] = actual
        item["retrieval_verified"] = True
        item.update(self.provenance)
        return item

    def mob_guidance(self, mob_name: str, *, character_level: Optional[int] = None) -> dict[str, Any]:
        """Historical guidance is advisory only; it never excludes or authorizes an attack."""
        clean = self._normal(mob_name)
        if not clean:
            return {"matched": False, "advisory_caution": False}
        scored = []
        for record in self.search_mobs(clean, limit=12):
            payload = record["payload"]
            line = self._normal(payload.get("mob_line"))
            keyword = self._normal(payload.get("keyword"))
            if clean in line:
                rank = 3
            elif line and any(token in line for token in clean.split()):
                rank = 2
            elif keyword and (keyword in clean.split() or clean in keyword):
                rank = 1
            else:
                continue
            deaths = int(payload.get("deaths") or 0)
            wins = int(payload.get("wins") or 0)
            kill_level = payload.get("kill_level")
            under_estimate = False
            try:
                under_estimate = character_level is not None and kill_level is not None and int(character_level) < int(kill_level)
            except (TypeError, ValueError):
                pass
            scored.append((rank, int(deaths > wins or under_estimate), record, deaths, wins, kill_level, under_estimate))
        if not scored:
            return {"matched": False, "advisory_caution": False, **self.provenance}
        scored.sort(key=lambda x: (-x[0], -x[1], x[2]["record_id"]))
        _, _, record, deaths, wins, kill_level, under_estimate = scored[0]
        return {
            "matched": True, "mob_name": mob_name,
            "source_mob_line": record["payload"].get("mob_line"),
            "wins": wins, "deaths": deaths,
            "flees": int(record["payload"].get("flees") or 0),
            "kill_level_estimate": kill_level,
            "character_level": character_level,
            "under_kill_level_estimate": under_estimate,
            "advisory_caution": bool(deaths > wins or under_estimate),
            "policy": "secondary_planner_tiebreak_only_never_autonomous_exclusion",
            "source_record_key": record["source_record_key"],
            **self.provenance,
        }

    def find_route(self, from_vnum: int, to_vnum: int, *, max_nodes: int = 10000) -> dict[str, Any]:
        """Return an archive graph route labelled unreconciled; never a sendable command plan."""
        if not self.available:
            return {"found": False, "reason": "persistent Cartobot evidence unavailable"}
        start, target = int(from_vnum), int(to_vnum)
        if start == target:
            return {"found": True, "nodes": [start], "directions": [],
                    "evidence_class": "historical_documented_unreconciled", **self.provenance}
        rows = self.conn.execute(
            "SELECT payload_json FROM issue2_cartobot_records WHERE dataset='cartobot_exits'"
        ).fetchall()
        graph: dict[int, list[tuple[int, str, dict[str, Any]]]] = {}
        for row in rows:
            edge = self._loads(row["payload_json"])
            src, dst = edge.get("from_vnum"), edge.get("to_vnum")
            if src is None or dst is None or edge.get("is_incomplete") or edge.get("is_locked"):
                continue
            try:
                graph.setdefault(int(src), []).append((int(dst), str(edge.get("direction") or ""), edge))
            except (TypeError, ValueError):
                continue
        queue = deque([start])
        parent: dict[int, Optional[tuple[int, str, dict[str, Any]]]] = {start: None}
        while queue and len(parent) <= int(max_nodes):
            node = queue.popleft()
            for nxt, direction, edge in graph.get(node, []):
                if nxt in parent:
                    continue
                parent[nxt] = (node, direction, edge)
                if nxt == target:
                    queue.clear()
                    break
                queue.append(nxt)
        if target not in parent:
            return {"found": False, "from_vnum": start, "to_vnum": target,
                    "reason": "no complete path in captured graph",
                    "evidence_class": "historical_documented_unreconciled", **self.provenance}
        nodes = [target]
        directions: list[str] = []
        edges: list[dict[str, Any]] = []
        cur = target
        while cur != start:
            prev, direction, edge = parent[cur]  # type: ignore[misc]
            nodes.append(prev)
            directions.append(direction)
            edges.append(edge)
            cur = prev
        return {
            "found": True, "from_vnum": start, "to_vnum": target,
            "nodes": list(reversed(nodes)), "directions": list(reversed(directions)),
            "edges": list(reversed(edges)), "locally_reconciled": False,
            "command_authorization": "not_authorized_by_archive_route",
            "evidence_class": "historical_documented_unreconciled",
            "verification_status": "not_live_verified", **self.provenance,
        }

    def knowledge_index_status(self) -> dict[str, Any]:
        """Report indexed coverage without implying every source fact is verified."""
        report: dict[str, Any] = {
            "database_full_text_available": bool(self._table_exists("botbrain_knowledge_fts")),
            "repository_full_text_available": bool(self._table_exists("botbrain_repository_fts")),
            "indexed_database_tables": 0, "database_source_rows": 0,
            "indexed_database_rows": 0, "unindexed_or_nontext_rows": None,
            "repository_tracked_files": None, "repository_unaccounted_files": None,
        }
        if self._table_exists("botbrain_knowledge_index_manifest"):
            row = self.conn.execute(
                "SELECT COUNT(*),COALESCE(SUM(source_rows),0),"
                "COALESCE(SUM(indexed_rows),0),COALESCE(SUM(empty_or_nontext_rows),0) "
                "FROM botbrain_knowledge_index_manifest"
            ).fetchone()
            report.update({
                "indexed_database_tables": int(row[0]), "database_source_rows": int(row[1]),
                "indexed_database_rows": int(row[2]), "unindexed_or_nontext_rows": int(row[3]),
            })
        if self._table_exists("botbrain_repository_index_state"):
            row = self.conn.execute(
                "SELECT tracked_files,indexed_text_files,indexed_binary_files,excluded_files,"
                "text_chunks,archive_entries,git_commit,indexed_at_utc "
                "FROM botbrain_repository_index_state WHERE singleton=1"
            ).fetchone()
            if row:
                report.update({
                    "repository_tracked_files": int(row[0]),
                    "repository_text_files": int(row[1]),
                    "repository_binary_files": int(row[2]),
                    "repository_excluded_files": int(row[3]),
                    "repository_text_chunks": int(row[4]),
                    "repository_archive_entries": int(row[5]),
                    "repository_commit": row[6], "repository_indexed_at_utc": row[7],
                    "repository_unaccounted_files": 0,
                })
        return report

    def search_all_knowledge(
        self, query: str, *, limit: int = 20,
        source_tables: Optional[list[str]] = None,
        include_repository: bool = False,
        include_engineering: bool = False,
    ) -> list[dict[str, Any]]:
        """Search all indexed DB facts and, optionally, repository source text with provenance.

        Search results are evidence leads, never automatic promotion to verified truth.
        Engineering source/tests are omitted from the gameplay-facing repository result
        set unless explicitly requested.
        """
        clean = str(query or "").strip()
        tokens = list(dict.fromkeys(re.findall(r"[a-z0-9_]{2,}", clean.lower())))[:12]
        if not tokens:
            return []
        cap = max(1, min(int(limit), 100))
        match_expr = " OR ".join('"' + token.replace('"', '""') + '"*' for token in tokens)
        results: list[dict[str, Any]] = []
        seen: set[tuple[str, str, str]] = set()
        if self._table_exists("botbrain_knowledge_fts"):
            clauses = ["botbrain_knowledge_fts MATCH ?"]
            args: list[Any] = [match_expr]
            if source_tables:
                names = [str(x) for x in source_tables if re.fullmatch(r"[A-Za-z0-9_]+", str(x))]
                if names:
                    clauses.append("source_table IN (" + ",".join("?" for _ in names) + ")")
                    args.extend(names)
            try:
                rows = self.conn.execute(
                    "SELECT source_table,source_key,evidence_class,content "
                    "FROM botbrain_knowledge_fts WHERE " + " AND ".join(clauses) +
                    " ORDER BY bm25(botbrain_knowledge_fts) LIMIT ?",
                    (*args, cap),
                ).fetchall()
            except sqlite3.Error:
                rows = []
            for row in rows:
                item = {
                    "source_table": row["source_table"], "source_key": row["source_key"],
                    "evidence_class": row["evidence_class"],
                    "content": str(row["content"] or "")[:2400],
                    "source_kind": "operational_database",
                    "verification_status": "preserve_source_status_do_not_promote",
                }
                key = (item["source_kind"], str(item["source_table"]), str(item["source_key"]))
                if key not in seen:
                    seen.add(key)
                    results.append(item)
        if include_repository and self._table_exists("botbrain_repository_fts") and len(results) < cap:
            clauses = ["botbrain_repository_fts MATCH ?"]
            args = [match_expr]
            if not include_engineering:
                clauses.append("category NOT IN ('engineering_source','engineering_test','configuration_or_identity')")
            try:
                rows = self.conn.execute(
                    "SELECT source_path,category,archive_entry,line_start,line_end,content "
                    "FROM botbrain_repository_fts WHERE " + " AND ".join(clauses) +
                    " ORDER BY bm25(botbrain_repository_fts) LIMIT ?",
                    (*args, cap - len(results)),
                ).fetchall()
            except sqlite3.Error:
                rows = []
            for row in rows:
                item = {
                    "source_path": row["source_path"], "category": row["category"],
                    "archive_entry": row["archive_entry"],
                    "line_start": row["line_start"], "line_end": row["line_end"],
                    "content": str(row["content"] or "")[:2400],
                    "source_kind": "repository_source",
                    "verification_status": "reference_only_requires_domain_validation",
                }
                key = (item["source_kind"], str(item["source_path"]), str(item["archive_entry"]))
                if key not in seen:
                    seen.add(key)
                    results.append(item)
        return results[:cap]

    def search_repository_sources(
        self, query: str, *, limit: int = 20, include_engineering: bool = False
    ) -> list[dict[str, Any]]:
        """Search repository files and archive members, retaining exact path and line ranges."""
        return self.search_all_knowledge(
            query, limit=limit, include_repository=True,
            include_engineering=include_engineering,
        )

    def decision_context(
        self, *, area: Optional[str] = None, room_vnum: Optional[int] = None,
        target_mob: Optional[str] = None, class_name: Optional[str] = None,
        level: Optional[int] = None,
    ) -> dict[str, Any]:
        result: dict[str, Any] = {
            "provenance": self.provenance, "area": None, "room": None,
            "target_mobs": [], "target_mob_guidance": {"matched": False, "advisory_caution": False},
            "class_skills": [], "spells": [], "class_catalogue": {},
            "items": [], "drops": [], "shops": {}, "prices": [],
            "quests": [], "trainers": {"quest_givers": [], "npc_instructions": []},
            "help_topics": [], "map_assets": [], "cautions": [],
            "evidence_class": "historical_documented_unreconciled",
            "verification_status": "not_live_verified",
            "related_evidence": [],
            "knowledge_index_status": self.knowledge_index_status(),
        }
        search_hint = area or target_mob or class_name or ""
        if area:
            result["area"] = self.get_area(area)
            result["map_assets"] = self.get_map_assets(area=area, limit=8)
            result["items"] = self.search_items(area, area=area, limit=8)
            result["shops"] = self.search_shops(area, limit=5)
            result["prices"] = self.search_prices(area, limit=8)
            result["quests"] = self.search_quests(area, limit=5)
            result["trainers"] = self.search_trainers(area, limit=5)
        if room_vnum is not None:
            result["room"] = self.get_room(int(room_vnum))
            result["map_assets"].extend(self.get_map_assets(room_vnum=int(room_vnum), limit=8))
        if target_mob:
            result["target_mobs"] = self.search_mobs(target_mob, limit=5)
            result["target_mob_guidance"] = self.mob_guidance(target_mob, character_level=level)
            result["drops"] = self.search_drops(target_mob, limit=8)
            result["items"].extend(self.search_items(target_mob, limit=5))
            if result["target_mob_guidance"].get("advisory_caution"):
                result["cautions"].append(result["target_mob_guidance"])
        if class_name:
            result["class_skills"] = self.search_skills("", class_name=class_name, limit=20)
            spell_data = self.search_spells("", class_name=class_name, limit=20)
            result["spells"] = spell_data["spells"]
            result["help_topics"] = spell_data["help_topics"]
            result["class_catalogue"] = self.search_classes(class_name, limit=5)
        elif search_hint:
            result["help_topics"] = self.search_help_topics(search_hint, limit=6)
        result["items"] = result["items"][:12]
        result["map_assets"] = list({
            item["asset_id"]: item for item in result["map_assets"]
        }.values())
        # Cross-domain search connects claims, source observations, danger/death data,
        # help/skills/quests and imported Cartobot records to the active decision.
        # Exact source status and provenance are retained on every returned record.
        hints = [x for x in (area, target_mob, class_name) if x]
        related: list[dict[str, Any]] = []
        seen_related: set[tuple[str, str]] = set()
        operational_tables = [
            "knowledge_claims", "knowledge_claim_evidence", "world_knowledge_entries",
            "world_relationships", "help_topics", "knowledge_unparsed_segments",
            "mob_danger_stats", "mob_encounters", "death_analyses", "kill_history",
            "mobs", "mob_spawns", "mob_respawns", "rooms", "room_exits",
            "raw_logs", "decision_traces", "quest_catalog", "skills", "items",
            "npc_instructions", "issue2_cartobot_records",
        ]
        if room_vnum is not None:
            hints.append(str(room_vnum))
        for hint in hints:
            for item in self.search_all_knowledge(hint, limit=8, source_tables=operational_tables):
                key = (str(item.get("source_table")), str(item.get("source_key")))
                if key not in seen_related:
                    seen_related.add(key)
                    related.append(item)
                if len(related) >= 24:
                    break
            if len(related) >= 24:
                break
        result["related_evidence"] = related
        return result
