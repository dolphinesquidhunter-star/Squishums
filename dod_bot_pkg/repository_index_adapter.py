"""Compatibility adapter for the repository-index Cartobot schema.
The archive importer writes cartobot_areas/rooms/mobs/items/exits and
cartobot_repository_map_assets. Older runtime retrieval expected the separate
issue2_cartobot_records/assets schema. This adapter reads either schema without
writing to the knowledge database or authorizing archived routes.
"""
from __future__ import annotations

import hashlib
import json
import re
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
    original_search_drops = PersistentKnowledgeStore.search_drops
    original_search_shops = PersistentKnowledgeStore.search_shops
    original_search_prices = PersistentKnowledgeStore.search_prices
    original_search_quests = PersistentKnowledgeStore.search_quests
    original_decision_context = PersistentKnowledgeStore.decision_context

    def has_rows(self: Any, table: str, where: str = "", params: tuple[Any, ...] = ()) -> bool:
        if not self._table_exists(table):
            return False
        try:
            return self.conn.execute(
                f'SELECT 1 FROM "{table}"' + (f" WHERE {where}" if where else "") + " LIMIT 1",
                params,
            ).fetchone() is not None
        except Exception:
            return False

    tables = {
        "cartobot_areas": ("cartobot_areas", "area", ("area", "slug", "status_text")),
        "cartobot_rooms": ("cartobot_rooms", "vnum", ("name", "area", "flags")),
        "cartobot_mobs": ("cartobot_mobs", "mob_key", ("mob_line", "keyword", "notes")),
        "cartobot_items": ("cartobot_items", "item_key", ("item_name", "area_name", "mob_source")),
        "cartobot_exits": ("cartobot_exits", "id", ("from_vnum", "to_vnum", "direction", "raw_token", "conflict_status")),
    }

    def direct_records(self: Any, dataset: str, *, query: str | None = None,
                       area: str | None = None, room_vnum: int | None = None,
                       limit: int = 20) -> list[dict[str, Any]]:
        # Prefer populated normalized tables; an empty legacy table must not shadow them.
        spec = tables.get(dataset)
        if self._table_exists("issue2_cartobot_records") and (
            spec is None or not self._table_exists(spec[0]) or not has_rows(self, spec[0])
        ):
            return original_records(self, dataset, query=query, area=area,
                                    room_vnum=room_vnum, limit=limit)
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
        # A populated normalized table can still be only a partial migration.
        # Merge matching legacy records so records absent from the normalized subset
        # remain discoverable; normalized rows win on duplicate source identities.
        if self._table_exists("issue2_cartobot_records"):
            legacy = original_records(
                self, dataset, query=query, area=area, room_vnum=room_vnum,
                limit=max(1, min(int(limit), 100)),
            )
            seen = {
                (str(item.get("source_table") or ""), str(item.get("source_record_key") or ""))
                for item in output
            }
            for item in legacy:
                identity = (
                    str(item.get("source_table") or ""),
                    str(item.get("source_record_key") or ""),
                )
                if identity not in seen:
                    output.append(item)
                    seen.add(identity)
        return output[:max(1, min(int(limit), 100))]

    def map_assets(self: Any, *, area: str | None = None,
                   room_vnum: int | None = None, limit: int = 100) -> list[dict[str, Any]]:
        table = "cartobot_repository_map_assets"
        if not has_rows(self, table):
            return original_map_assets(self, area=area, room_vnum=room_vnum, limit=limit)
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
        table = "cartobot_repository_map_assets"
        if not self._table_exists(table):
            return original_get_asset(self, asset_id)
        row = self.conn.execute(
            "SELECT * FROM cartobot_repository_map_assets WHERE asset_path=?",
            (str(asset_id),),
        ).fetchone()
        if row is None:
            return original_get_asset(self, asset_id)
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

    def search_drops(self: Any, mob_name: str, limit: int = 20) -> list[dict[str, Any]]:
        if self._table_exists("mob_drops") and int(self.conn.execute("SELECT COUNT(*) FROM mob_drops").fetchone()[0]) > 0:
            return original_search_drops(self, mob_name, limit=limit)
        if not self._table_exists("cartobot_items"):
            return original_search_drops(self, mob_name, limit=limit)
        q = f"%{str(mob_name).lower()}%"
        rows = self.conn.execute(
            "SELECT * FROM cartobot_items WHERE LOWER(COALESCE(how_obtained,'')) LIKE '%dropped by%' "
            "AND (LOWER(COALESCE(mob_source,'')) LIKE ? OR LOWER(COALESCE(how_obtained,'')) LIKE ?) "
            "ORDER BY item_name LIMIT ?",
            (q, q, max(1, min(int(limit), 100))),
        ).fetchall()
        result = []
        for row in rows:
            item = dict(row)
            count_match = re.search(r"(\d+)\s+looted", str(item.get("price_text") or ""), re.I)
            result.append({
                **item, "mob_name": item.get("mob_source"),
                "drop_count": item.get("loot_count") if item.get("loot_count") is not None
                    else (int(count_match.group(1)) if count_match else None),
                "source_table": "cartobot_items",
                "evidence_class": "historical_cartobot_drop_observation",
                "verification_status": "not_live_verified",
            })
        return result

    def search_shops(self: Any, query: str = "", limit: int = 20) -> dict[str, Any]:
        def historical_vendor_snapshot() -> dict[str, Any]:
            if not self._table_exists("cartobot_items"):
                return {"available": False, "shops": [], "shop_items": [], "populated": False}
            q = f"%{str(query).lower()}%"
            rows = self.conn.execute(
                "SELECT * FROM cartobot_items WHERE LOWER(COALESCE(how_obtained,''))='sold' "
                "AND (LOWER(COALESCE(item_name,'')) LIKE ? OR LOWER(COALESCE(area_name,'')) LIKE ? "
                "OR LOWER(COALESCE(room_title,'')) LIKE ?)",
                (q, q, q),
            ).fetchall()
            shops: dict[tuple[str, int | None, str], dict[str, Any]] = {}
            items = []
            for row in rows:
                item = dict(row)
                area_name = str(item.get("area_name") or "")
                room_vnum = int(item["room_vnum"]) if item.get("room_vnum") is not None else None
                room_title = str(item.get("room_title") or "")
                key = (area_name, room_vnum, room_title)
                shop_key = f"cartobot-shop:{area_name}:{room_vnum}:{room_title}"
                shop = shops.setdefault(key, {
                    "shop_key": shop_key, "shopkeeper": None, "shopkeeper_identified": False,
                    "area": area_name, "room_vnum": room_vnum, "room_title": room_title,
                    "item_count": 0, "snapshot_id": item.get("snapshot_id"),
                    "source_table": "cartobot_items",
                    "evidence_class": "historical_vendor_stock_location",
                    "verification_status": "not_live_verified",
                })
                shop["item_count"] += 1
                items.append({
                    "shop_key": shop_key, "item_name": item.get("item_name"),
                    "price": item.get("price_text"), "price_text": item.get("price_text"),
                    "price_copper": item.get("price_copper"), "area": area_name,
                    "room_vnum": room_vnum, "room_title": room_title,
                    "source_record_key": item.get("item_key"), "snapshot_id": item.get("snapshot_id"),
                    "source_table": "cartobot_items",
                    "evidence_class": "historical_vendor_stock_listing",
                    "verification_status": "not_live_verified",
                })
            shop_rows = sorted(shops.values(), key=lambda x: (x["area"], x["room_vnum"] or -1, x["room_title"]))
            return {
                "available": True, "shops": shop_rows[:max(1, min(int(limit), 100))],
                "shop_items": items[:max(1, min(int(limit) * 30, 500))],
                "populated": bool(shop_rows or items), "shopkeeper_names_available": False,
                "source_table_counts": {"cartobot_sold_items": len(items), "cartobot_vendor_locations": len(shop_rows)},
                "evidence_class": "historical_cartobot_vendor_stock",
                "verification_status": "documented_not_live_verified",
            }

        normalized: dict[str, Any] | None = None
        if self._table_exists("shops") and self._table_exists("shop_items"):
            if int(self.conn.execute("SELECT COUNT(*) FROM shops").fetchone()[0]) > 0:
                normalized = original_search_shops(self, query, limit=limit)
                historical = historical_vendor_snapshot()
                if historical.get("populated"):
                    # Keep historical observations in separate fields: they must never
                    # be mistaken for live shopkeepers, stock, prices, or buy authority.
                    return {
                        **normalized,
                        "historical_shops": historical["shops"],
                        "historical_shop_items": historical["shop_items"],
                        "historical_populated": True,
                        "historical_evidence_class": historical["evidence_class"],
                        "historical_verification_status": historical["verification_status"],
                        "historical_shopkeeper_names_available": False,
                    }
                return normalized
        historical = historical_vendor_snapshot()
        if historical.get("populated"):
            return historical
        return original_search_shops(self, query, limit=limit)

    def search_prices(self: Any, query: str = "", limit: int = 30) -> list[dict[str, Any]]:
        if self._table_exists("shop_items") and int(self.conn.execute("SELECT COUNT(*) FROM shop_items").fetchone()[0]) > 0:
            return original_search_prices(self, query, limit=limit)
        if not self._table_exists("cartobot_items"):
            return original_search_prices(self, query, limit=limit)
        q = f"%{str(query).lower()}%"
        rows = self.conn.execute(
            "SELECT * FROM cartobot_items WHERE LOWER(COALESCE(how_obtained,''))='sold' "
            "AND COALESCE(price_text,'')<>'' "
            "AND (LOWER(COALESCE(item_name,'')) LIKE ? OR LOWER(COALESCE(area_name,'')) LIKE ? "
            "OR LOWER(COALESCE(room_title,'')) LIKE ?) ORDER BY item_name LIMIT ?",
            (q, q, q, max(1, min(int(limit), 100))),
        ).fetchall()
        return [{
            **dict(row), "price": row["price_text"], "source_table": "cartobot_items",
            "evidence_class": "historical_cartobot_vendor_price",
            "verification_status": "documented_not_live_verified",
        } for row in rows]

    def search_quests(self: Any, query: str, limit: int = 20) -> list[dict[str, Any]]:
        if self._table_exists("quest_catalog") and int(self.conn.execute("SELECT COUNT(*) FROM quest_catalog").fetchone()[0]) > 0:
            return original_search_quests(self, query, limit=limit)
        if not self._table_exists("world_knowledge_entries"):
            return original_search_quests(self, query, limit=limit)
        q = f"%{str(query).lower()}%"
        has_help = self._table_exists("help_topics")
        join = " LEFT JOIN help_topics h ON UPPER(h.primary_keyword)=UPPER(e.source_topic)" if has_help else ""
        body = " OR LOWER(COALESCE(h.body_plain,'')) LIKE ?" if has_help else ""
        sql = (
            "SELECT e.*,h.body_plain AS help_body FROM world_knowledge_entries e" + join
            + " WHERE e.category='quest' AND (LOWER(e.name) LIKE ? OR LOWER(e.source_topic) LIKE ? "
            + "OR LOWER(COALESCE(e.summary,'')) LIKE ?" + body + ") "
            + "ORDER BY e.confidence DESC,e.name LIMIT ?"
        )
        args: list[Any] = [q, q, q]
        if has_help:
            args.append(q)
        args.append(max(1, min(int(limit), 100)))
        rows = self.conn.execute(sql, args).fetchall()
        return [{
            **dict(row), "source_table": "world_knowledge_entries",
            "quest_name": row["name"], "story_text": row["help_body"] or row["summary"],
            "evidence_class": "quest_help_reference_not_active_quest_state",
            "verification_status": "documented_not_live_verified",
            "source_sha256": row["source_sha256"],
        } for row in rows]

    def search_passages(self: Any, query: str = "", limit: int = 20) -> list[dict[str, Any]]:
        if not self._table_exists("cartobot_passages"):
            return []
        q = f"%{str(query).lower()}%"
        rows = self.conn.execute(
            "SELECT * FROM cartobot_passages WHERE LOWER(COALESCE(destination,'')) LIKE ? "
            "OR LOWER(COALESCE(npc_name,'')) LIKE ? OR CAST(from_vnum AS TEXT) LIKE ? "
            "ORDER BY destination LIMIT ?",
            (q, q, q, max(1, min(int(limit), 100))),
        ).fetchall()
        return [{
            **dict(row), "source_table": "cartobot_passages",
            "evidence_class": "historical_cartobot_passage_observation",
            "verification_status": "not_live_verified",
            "command_authorization": "requires_live_room_and_npc_reconciliation",
        } for row in rows]

    def search_discrepancies(self: Any, *, room_vnum: int | None = None,
                             category: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        if not self._table_exists("cartobot_discrepancies"):
            return []
        clauses = []
        args: list[Any] = []
        if room_vnum is not None:
            clauses.append("vnum=?")
            args.append(int(room_vnum))
        if category:
            clauses.append("category=?")
            args.append(str(category))
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        rows = self.conn.execute(
            "SELECT * FROM cartobot_discrepancies" + where
            + " ORDER BY category,vnum,direction LIMIT ?",
            (*args, max(1, min(int(limit), 500))),
        ).fetchall()
        return [{
            **dict(row), "source_table": "cartobot_discrepancies",
            "evidence_class": "historical_map_reconciliation_discrepancy",
            "verification_status": "unresolved_until_local_reconciliation",
            "command_authorization": "not_authorized",
        } for row in rows]

    def decision_context(self: Any, *, area: str | None = None,
                         room_vnum: int | None = None, target_mob: str | None = None,
                         class_name: str | None = None, level: int | None = None) -> dict[str, Any]:
        result = original_decision_context(
            self, area=area, room_vnum=room_vnum, target_mob=target_mob,
            class_name=class_name, level=level,
        )
        if area or room_vnum is not None:
            result["passages"] = self.search_passages(area or str(room_vnum), limit=8)
        if room_vnum is not None:
            result["cartobot_discrepancies"] = self.search_discrepancies(room_vnum=int(room_vnum), limit=30)
            result["cartobot_exit_candidates"] = self._records("cartobot_exits", query=str(room_vnum), limit=12)
        return result

    def find_route(self: Any, from_vnum: int, to_vnum: int, *, max_nodes: int = 10000) -> dict[str, Any]:
        if not has_rows(self, "cartobot_exits"):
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
    PersistentKnowledgeStore.search_drops = search_drops
    PersistentKnowledgeStore.search_shops = search_shops
    PersistentKnowledgeStore.search_prices = search_prices
    PersistentKnowledgeStore.search_quests = search_quests
    PersistentKnowledgeStore.search_passages = search_passages
    PersistentKnowledgeStore.search_discrepancies = search_discrepancies
    PersistentKnowledgeStore.decision_context = decision_context
    PersistentKnowledgeStore._repository_index_adapter_installed = True
