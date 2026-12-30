#!/usr/bin/env python3
"""Offline runtime integration probe against a real ingested candidate SQLite DB.

This executes the existing BotBrain, WorldIntelligenceEngine and TaskPlanner code.
It does not connect to a MUD, send commands, or mutate source capture files.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
from pathlib import Path
import sys

# Make package imports work when this script is invoked by path from CI.
REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from dod_bot_pkg.brain import BotBrain
from dod_bot_pkg.config import BotConfig
from dod_bot_pkg.db import BotDatabase


def probe(path: Path) -> dict:
    path = path.resolve()
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    try:
        area = con.execute(
            """
            SELECT area_slug, area_name, COUNT(*) AS assets
            FROM knowledge_assets
            WHERE area_slug IS NOT NULL AND area_name IS NOT NULL
            GROUP BY area_slug, area_name
            ORDER BY assets DESC, area_slug
            LIMIT 1
            """
        ).fetchone()
        if not area:
            raise AssertionError("no map assets have an explicit area association")
        area_slug = str(area["area_slug"])
        area_name = str(area["area_name"])
        room = con.execute(
            """
            SELECT vnum, name
            FROM cartobot_rooms
            WHERE LOWER(area) = LOWER(?)
            ORDER BY visits DESC, vnum
            LIMIT 1
            """,
            (area_name,),
        ).fetchone()
        room_vnum = int(room["vnum"]) if room else None
        asset = con.execute(
            """
            SELECT asset_id, source_path, source_sha256, byte_size, content
            FROM knowledge_assets
            WHERE area_slug = ?
            ORDER BY source_path
            LIMIT 1
            """,
            (area_slug,),
        ).fetchone()
        if not asset:
            raise AssertionError(f"area {area_slug} unexpectedly has no stored asset")
        bytes_hash = hashlib.sha256(bytes(asset["content"])).hexdigest()
        if bytes_hash != str(asset["source_sha256"]):
            raise AssertionError("stored asset BLOB hash differs from its declared source SHA-256")
        if len(bytes(asset["content"])) != int(asset["byte_size"]):
            raise AssertionError("stored asset BLOB size differs from byte_size")
    finally:
        con.close()

    brain = BotBrain(BotConfig(db_path=str(path)))
    try:
        world = brain.world_intel.get_persistent_world_context(
            area_name=area_name,
            room_vnum=room_vnum,
            query=area_name,
            limit=20,
        )
        if not world["area"]["resolved"]:
            raise AssertionError("real Botbrain world-intelligence query failed to resolve its indexed area")
        if not world.get("map_assets"):
            raise AssertionError("real Botbrain world-intelligence query returned no persistent map asset references")
        world_asset = next(
            (x for x in world["map_assets"] if x["asset_id"] == str(asset["asset_id"])),
            None,
        )
        if not world_asset:
            raise AssertionError("persistent asset reference was not returned to runtime context")

        state = dict(brain.db.get_character_state())
        state.update({
            "char_name": state.get("char_name") or "Issue2OfflineProbe",
            "level": max(1, int(state.get("level") or 12)),
            "class_name": "Warrior",
            "classes": ["Warrior"],
            "area": area_name,
            "room_area": area_name,
            "room_vnum": room_vnum,
            "room_key": str(room_vnum) if room_vnum is not None else "",
            "hp_cur": max(100, int(state.get("hp_cur") or 100)),
            "hp_max": max(100, int(state.get("hp_max") or 100)),
            "mp_cur": max(100, int(state.get("mp_cur") or 100)),
            "mp_max": max(100, int(state.get("mp_max") or 100)),
            "moves_cur": max(100, int(state.get("moves_cur") or 100)),
            "moves_max": max(100, int(state.get("moves_max") or 100)),
        })
        priorities = brain.planner.get_knowledge_guided_priorities(state)
        runtime_asset_ids = [x.get("asset_id") for x in priorities.get("map_assets", [])]
        if str(asset["asset_id"]) not in runtime_asset_ids:
            raise AssertionError("planner priorities did not carry the retrieved map asset ID")
        planned = brain.planner.plan_next_task(state)
        task_context = (planned.metadata or {}).get("knowledge_context") or {}
        persistent_context = task_context.get("persistent_world_knowledge") or {}
        if str(asset["asset_id"]) not in (persistent_context.get("map_asset_ids") or []):
            raise AssertionError("selected PlannedTask metadata did not retain persistent map asset references")
        if persistent_context.get("local_verification_performed") is not False:
            raise AssertionError("Cartobot source data was incorrectly labelled locally verified")
        return {
            "status": "PASS",
            "evidence_class": "real_ingested_database_offline_runtime",
            "database_path": path.name,
            "database_bytes": path.stat().st_size,
            "database_sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
            "area": area_name,
            "area_slug": area_slug,
            "room_vnum": room_vnum,
            "asset_id": asset["asset_id"],
            "asset_source_path": asset["source_path"],
            "asset_sha256": asset["source_sha256"],
            "asset_blob_sha256": bytes_hash,
            "asset_bytes": len(bytes(asset["content"])),
            "world_context_room_count": len(world.get("rooms") or []),
            "world_context_exit_count": len(world.get("exits") or []),
            "world_context_asset_count": len(world.get("map_assets") or []),
            "planner_asset_reference_count": len(runtime_asset_ids),
            "planned_task_type": planned.task_type,
            "planned_task_category": planned.category,
            "planned_task_retains_asset_reference": True,
            "local_verification_performed": False,
            "live_game_actions": 0,
        }
    finally:
        brain.db.close()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--database", required=True, type=Path)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    result = probe(args.database)
    rendered = json.dumps(result, indent=2, sort_keys=True) + "\n"
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(rendered, encoding="utf-8")
    print(rendered, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
