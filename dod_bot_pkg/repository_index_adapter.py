"""Compatibility adapter for the repository-index Cartobot schema.
The archive importer writes cartobot_areas/rooms/mobs/items/exits and
cartobot_repository_map_assets. Older runtime retrieval expected the separate
issue2_cartobot_records/assets schema. This adapter reads either schema without
writing to the knowledge database or authorizing archived routes.
"""
from __future__ import annotations

import hashlib
import json
from collections import deque
from typing import Any


def install(PersistentKnowledgeStore: type) -> None:
    """Install backward-compatible readers on PersistentKnowledgeStore."""
    if getattr(PersistentKnowledgeStore, "_repository_index_adapter_installed", False):
        return

    original_records = PersistentKnowledgeStore._records
    original_map_assets = PersistentKnowledgeStore.get_map_assets
    original_get_asset = PersistentKnowledgeStore.get_asset
    original_find_route = PersistentKnowledgeStore.find_route

    tables = {
        "cartobot_areas": ("cartobot_areas", "area", ("area", "slug", "status_text")),
        "cartobot_rooms": ("cartobot_rooms", "vnum", ("name", "area", "flags")),
        "cartobot_mobs": ("cartobot_mobs", "mob_key", ("mob_line", "keyword", "notes")),
        "cartobot_items": ("cartobot_items", "item_key", ("item_name", "area_name", "mob_source")),
    }

    def direct_records(self: Any, dataset: str, *, query: str | None = None,
                       area: str | None = None, room_vnum: int | None = None,
                       limit: int = 20) -> list[dict[str, Any]]:
        if self._table_exists("issue2_cartobot_records"):
            return original_records(self, dataset, query=query, area=area,
                                    room_vnum=room_vnum, limit=limit)
        spec = tables.get(dataset)
        if not spec:
            return []
        table, key_col, search_cols = spec
        if not self._table_exists(table):
            return []
        clauses: list[str] = []
        args: list[Any] = []
        if query:
            clauses.append("(" + " OR ".join(
                f"LOWER(COALESCE(\"{col}\",'')) LIKE ?" for col in search_cols
            ) + ")")
            args.extend([f"%{query.lower()}%"] * len(search_cols))
        if area and table in {"cartobot_rooms", "cartobot_items"}:
            area_col = "area" if table == "cartobot_rooms" else "area_name"
            clauses.append(f"LOWER(COALESCE(\"{area_col}\",'')) LIKE ?")
            args.append(f"%{area.lower()}%")
        if room_vnum is not None and table == "cartobot_rooms":
            clauses.append("vnum=?")
            args.append(int(room_vnum))
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        rows = self.conn.execute(
            f'SELECT * FROM "{table}"{where} ORDER BY "{key_col}" LIMIT ?',
            (*args, max(1, min(int(limit), 100))),
        ).fetchall()
        output = []
        for row in rows:
            payload = dict(row)
            key = str(payload.get(key_col, ""))
            encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
            digest = hashlib.sha256(encoded.encode("utf-8")).hexdigest()
            output.append({
                "record_id": None, "dataset": dataset, "source_table": table,
                "source_record_key": key, "record_sha256": digest,
                "area_name": payload.get("area") or payload.get("area_name"),
                "room_vnum": payload.get("vnum") or payload.get("room_vnum"),
                "entity_name": payload.get("area") or payload.get("name")
                    or payload.get("mob_line") or payload.get("item_name"),
                "payload": payload, "snapshot_id": payload.get("snapshot_id"),
                **self.provenance,
                "evidence_class": "historical_cartobot_repository_snapshot",
                "verification_status": "not_live_verified",
            })
        return output

    def map_assets(self: Any, *, area: str | None = None,
                   room_vnum: int | None = None, limit: int = 100) -> list[dict[str, Any]]:
        if self._table_exists("issue2_cartobot_assets"):
            return original_map_assets(self, area=area, room_vnum=room_vnum, limit=limit)
        table = "cartobot_repository_map_assets"
        if not self._table_exists(table):
            return []
        clauses: list[str] = []
        args: list[Any] = []
        if area:
            clauses.append("(LOWER(COALESCE(area_slug,'')) LIKE ? OR LOWER(COALESCE(asset_path,'')) LIKE ?)")
            args.extend([f"%{area.lower()}%", f"%{area.lower()}%"])
        rows = self.conn.execute(
            "SELECT asset_path,asset_type,area_slug,source_url,panel,heading,"
            "content_sha256,byte_size,snapshot_id FROM cartobot_repository_map_assets"
            + (" WHERE " + " AND ".join(clauses) if clauses else "")
            + " ORDER BY asset_path LIMIT ?",
            (*args, max(1, min(int(limit), 500))),
        ).fetchall()
        result = []
        for row in rows:
            item = dict(row)
            item.update({
                "asset_id": item["asset_path"], "source_path": item["asset_path"],
                "source_sha256": item["content_sha256"],
                "media_type": item["asset_type"], "asset_format": item["asset_type"],
                "room_vnum": None, "location_status": "area_slug_only" if item.get("area_slug") else "unlocated",
                "metadata": {"source_url": item.get("source_url"), "panel": item.get("panel"),
                             "heading": item.get("heading")},
                **self.provenance,
                "evidence_class": "historical_cartobot_map_asset",
                "verification_status": "not_live_verified",
            })
            result.append(item)
        return result

    def get_asset(self: Any, asset_id: str) -> dict[str, Any] | None:
        if self._table_exists("issue2_cartobot_assets"):
            return original_get_asset(self, asset_id)
        table = "cartobot_repository_map_assets"
        if not self._table_exists(table):
            return None
        row = self.conn.execute(
            "SELECT * FROM cartobot_repository_map_assets WHERE asset_path=?",
            (str(asset_id),),
        ).fetchone()
        if row is None:
            return None
        item = dict(row)
        blob = bytes(item.get("content") or b"")
        actual = hashlib.sha256(blob).hexdigest()
        if actual != item.get("content_sha256") or len(blob) != int(item.get("byte_size") or 0):
            raise ValueError(f"Stored repository map asset integrity failure: {asset_id}")
        item.update({
            "asset_id": item["asset_path"], "source_path": item["asset_path"],
            "source_sha256": actual, "retrieved_sha256": actual,
            "content": blob, "retrieval_verified": True,
            "evidence_class": "historical_cartobot_map_asset",
            "verification_status": "not_live_verified", **self.provenance,
        })
        return item

    def find_route(self: Any, from_vnum: int, to_vnum: int, *, max_nodes: int = 10000) -> dict[str, Any]:
        if self._table_exists("issue2_cartobot_records"):
            return original_find_route(self, from_vnum, to_vnum, max_nodes=max_nodes)
        if not self._table_exists("cartobot_exits"):
            return original_find_route(self, from_vnum, to_vnum, max_nodes=max_nodes)
        start, target = int(from_vnum), int(to_vnum)
        if start == target:
            return {"found": True, "nodes": [start], "directions": [],
                    "locally_reconciled": False,
                    "command_authorization": "not_authorized_by_archive_route",
                    "evidence_class": "historical_documented_unreconciled", **self.provenance}
        rows = self.conn.execute(
            "SELECT from_vnum,direction,to_vnum,is_locked,is_incomplete,raw_token,conflict_status "
            "FROM cartobot_exits WHERE to_vnum IS NOT NULL"
        ).fetchall()
        graph: dict[int, list[tuple[int, str, dict[str, Any]]]] = {}
        for row in rows:
            edge = dict(row)
            if edge.get("is_locked") or edge.get("is_incomplete"):
                continue
            graph.setdefault(int(edge["from_vnum"]), []).append(
                (int(edge["to_vnum"]), str(edge.get("direction") or ""), edge)
            )
        queue = deque([start])
        parent: dict[int, Any] = {start: None}
        while queue and len(parent) <= max(1, int(max_nodes)):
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
        nodes, directions, edges = [target], [], []
        current = target
        while current != start:
            previous, direction, edge = parent[current]
            nodes.append(previous)
            directions.append(direction)
            edges.append(edge)
            current = previous
        return {
            "found": True, "from_vnum": start, "to_vnum": target,
            "nodes": list(reversed(nodes)), "directions": list(reversed(directions)),
            "edges": list(reversed(edges)), "locally_reconciled": False,
            "command_authorization": "not_authorized_by_archive_route",
            "evidence_class": "historical_documented_unreconciled",
            "verification_status": "not_live_verified", **self.provenance,
        }

    PersistentKnowledgeStore._records = direct_records
    PersistentKnowledgeStore.get_map_assets = map_assets
    PersistentKnowledgeStore.get_asset = get_asset
    PersistentKnowledgeStore.find_route = find_route
    PersistentKnowledgeStore._repository_index_adapter_installed = True
