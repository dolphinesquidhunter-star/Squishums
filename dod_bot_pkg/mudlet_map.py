"""Display-only Mudlet Map-Message Builder for Dawn of Demise (Python 3.10+ stdlib only).

Builds batched, display-only map operations for Mudlet's built-in mapper:
- Uses game vnum as Mudlet room ID.
- Resolves area names from the `areas` table.
- NEVER overwrites or deletes pre-existing user rooms in Mudlet.
- Marks bot-created rooms via `setRoomUserData` (`dod_bot_created = "1"`).
- Flags changed vnum titles in logs instead of overwriting existing titles.
- Colours danger rooms red, marks unexplored exits, and colours secret/hidden discoveries.
- Chunks messages into small batches (`map_batch`) so the game connection is never slowed.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Iterable, Optional

from dod_bot_pkg.db import BotDatabase

logger = logging.getLogger("dod_mudlet_map")

ENV_NORMAL = 258
ENV_DANGER = 260
ENV_SECRET = 261

COLOR_SPECS: dict[str, dict[str, Any]] = {
    "normal": {"color_role": "normal", "color": "slate", "env_id": ENV_NORMAL, "rgb": [71, 85, 105]},
    "danger": {"color_role": "danger", "color": "red", "env_id": ENV_DANGER, "rgb": [220, 38, 38]},
    "secret": {"color_role": "secret", "color": "magenta", "env_id": ENV_SECRET, "rgb": [192, 38, 211]},
}

DEFAULT_BATCH_SIZE = 10
EmitMudletFn = Callable[[dict[str, Any]], Awaitable[None]]


@dataclass
class MapBuildResult:
    ops: list[dict[str, Any]] = field(default_factory=list)
    title_flags: list[dict[str, Any]] = field(default_factory=list)
    skipped_existing: list[int] = field(default_factory=list)
    pending_mirrored_titles: dict[int, str] = field(default_factory=dict)


def _parse_bool(val: Any, default: bool = False) -> bool:
    if val is None:
        return default
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        return bool(val)
    s = str(val).strip().lower()
    if s in ("", "0", "false", "no", "off", "none", "null"):
        return False
    if s in ("1", "true", "yes", "on"):
        return True
    return default


def _is_valid_mudlet_room_title(title: str) -> bool:
    clean = str(title or "").strip()
    if not clean or clean == "Unknown Room":
        return False
    low = clean.lower()
    if low.startswith(("you are carrying", "you are wearing")):
        return False
    from dod_bot_pkg.mapper import EXITS_LINE_RE, _is_non_room_interleaved_line

    if EXITS_LINE_RE.match(clean) or _is_non_room_interleaved_line(clean):
        return False
    return True


class MudletMapBuilder:
    """Builds safe, incremental or full display-only Mudlet mapper batches."""

    def __init__(self, db: BotDatabase, *, batch_size: int = DEFAULT_BATCH_SIZE) -> None:
        self.db = db
        self.batch_size = max(1, int(batch_size))
        # vnum -> {"title": Optional[str], "bot_created": bool}
        self.existing_mudlet_rooms: dict[int, dict[str, Any]] = {}
        saved_titles = self.db.get_kv("mudlet_mirrored_titles", {}) or {}
        cleaned_titles = {
            int(k): str(v)
            for k, v in saved_titles.items()
            if _is_valid_mudlet_room_title(str(v))
        }
        self._mirrored_titles: dict[int, str] = cleaned_titles
        self._reported_title_conflicts: set[tuple[int, str, str]] = set()
        if len(cleaned_titles) != len(saved_titles):
            self._persist_mirrored_titles()

    def register_existing_mudlet_rooms(
        self,
        rooms: dict[int, dict[str, Any]] | Iterable[int],
    ) -> None:
        """Record which vnums already exist in Mudlet and whether the bot created them."""
        if isinstance(rooms, dict):
            for vnum, meta in rooms.items():
                iv = int(vnum)
                if isinstance(meta, dict):
                    self.existing_mudlet_rooms[iv] = {
                        "title": meta.get("title"),
                        "bot_created": _parse_bool(meta.get("bot_created"), False),
                    }
                else:
                    self.existing_mudlet_rooms[iv] = {
                        "title": str(meta) if meta is not None else None,
                        "bot_created": False,
                    }
        else:
            for vnum in rooms:
                iv = int(vnum)
                self.existing_mudlet_rooms.setdefault(
                    iv, {"title": None, "bot_created": False}
                )

    def _persist_mirrored_titles(self) -> None:
        self.db.set_kv(
            "mudlet_mirrored_titles",
            {str(k): v for k, v in self._mirrored_titles.items()},
        )

    def resolve_area_name(self, area_name: Optional[str]) -> str:
        raw = (area_name or "").strip()
        if not raw:
            return "Unknown Area"
        row = self.db.get_area(raw)
        if row:
            return str(row["name"])
        all_areas = self.db.conn.execute("SELECT name FROM areas").fetchall()
        low = raw.lower()
        for r in all_areas:
            if str(r["name"]).lower() == low:
                return str(r["name"])
        return raw

    def _normalize_existing_map(
        self, existing_mudlet_rooms: Optional[dict[int, dict[str, Any]] | Iterable[int]]
    ) -> dict[int, dict[str, Any]]:
        merged = {k: dict(v) for k, v in self.existing_mudlet_rooms.items()}
        if existing_mudlet_rooms is not None:
            if isinstance(existing_mudlet_rooms, dict):
                for vnum, meta in existing_mudlet_rooms.items():
                    iv = int(vnum)
                    if isinstance(meta, dict):
                        merged[iv] = {
                            "title": meta.get("title"),
                            "bot_created": _parse_bool(meta.get("bot_created"), False),
                        }
                    else:
                        merged[iv] = {"title": str(meta) if meta else None, "bot_created": False}
            else:
                for vnum in existing_mudlet_rooms:
                    iv = int(vnum)
                    merged.setdefault(iv, {"title": None, "bot_created": False})
        return merged

    def build_operations(
        self,
        *,
        rooms: Optional[list[dict[str, Any]]] = None,
        exits: Optional[list[dict[str, Any]]] = None,
        existing_mudlet_rooms: Optional[dict[int, dict[str, Any]] | Iterable[int]] = None,
        secret_room_keys: Optional[set[str]] = None,
        current_vnum: Optional[int] = None,
        persist_titles: bool = False,
    ) -> MapBuildResult:
        """Build safe Mudlet map operations from DB or saved room/exit lists."""
        if rooms is None:
            rooms = [
                dict(r)
                for r in self.db.conn.execute(
                    "SELECT * FROM rooms ORDER BY first_seen ASC, vnum ASC"
                ).fetchall()
            ]
        if exits is None:
            exits = [
                dict(e)
                for e in self.db.conn.execute("SELECT * FROM room_exits ORDER BY id ASC").fetchall()
            ]
        if secret_room_keys is None:
            secret_room_keys = {
                str(r["room_key"])
                for r in self.db.conn.execute("SELECT DISTINCT room_key FROM secret_discoveries").fetchall()
            }

        exits_by_room_key: dict[str, list[dict[str, Any]]] = {}
        exits_by_vnum: dict[int, list[dict[str, Any]]] = {}
        for ex in exits:
            rk = ex.get("from_room_key")
            if rk:
                exits_by_room_key.setdefault(str(rk), []).append(ex)
            fv = ex.get("from_vnum")
            if fv is not None:
                exits_by_vnum.setdefault(int(fv), []).append(ex)

        existing_map = self._normalize_existing_map(existing_mudlet_rooms)
        seen_titles: dict[int, str] = dict(self._mirrored_titles)

        result = MapBuildResult()
        titles_updated = False

        for room in rooms:
            vnum = int(room["vnum"])
            title = str(room["title"]).strip()
            if not _is_valid_mudlet_room_title(title):
                continue
            area = self.resolve_area_name(room.get("area"))
            room_key = str(room.get("room_key") or f"{vnum}::{title}::{area}")

            room_exits = exits_by_room_key.get(room_key)
            if room_exits is None:
                room_exits = [
                    e
                    for e in exits_by_vnum.get(vnum, [])
                    if not e.get("from_room_key") or str(e.get("from_room_key")) == room_key
                ]
            is_dangerous = _parse_bool(room.get("dangerous"), False)
            has_secret = (
                _parse_bool(room.get("has_secret"), False)
                or (room_key in secret_room_keys)
                or any(_parse_bool(e.get("is_secret"), False) for e in room_exits)
            )

            color_spec = (
                COLOR_SPECS["danger"]
                if is_dangerous
                else (COLOR_SPECS["secret"] if has_secret else COLOR_SPECS["normal"])
            )

            existing = existing_map.get(vnum)
            if existing is not None and not existing.get("bot_created", False):
                result.skipped_existing.append(vnum)
                ext_title = existing.get("title")
                if ext_title and ext_title != title:
                    conflict_key = (vnum, str(ext_title), str(title))
                    if conflict_key not in self._reported_title_conflicts:
                        self._reported_title_conflicts.add(conflict_key)
                        flag = {
                            "vnum": vnum,
                            "old_title": ext_title,
                            "new_title": title,
                            "reason": "existing_non_bot_room_title_mismatch",
                        }
                        result.title_flags.append(flag)
                        logger.warning(
                            "Mudlet map conflict on existing vnum #%d: Mudlet='%s', DB='%s' (keeping Mudlet room untouched).",
                            vnum,
                            ext_title,
                            title,
                        )
                        result.ops.append(
                            {
                                "op": "flag_title_change",
                                "display_only": True,
                                "vnum": vnum,
                                "old_title": ext_title,
                                "new_title": title,
                                "bot_created": False,
                            }
                        )
                continue

            known_title = (
                existing.get("title") if (existing and existing.get("title")) else seen_titles.get(vnum)
            )
            if known_title is not None and known_title != title:
                conflict_key = (vnum, str(known_title), str(title))
                if conflict_key not in self._reported_title_conflicts:
                    self._reported_title_conflicts.add(conflict_key)
                    flag = {
                        "vnum": vnum,
                        "old_title": known_title,
                        "new_title": title,
                        "reason": "vnum_title_changed",
                    }
                    result.title_flags.append(flag)
                    logger.warning(
                        "Vnum #%d title changed from '%s' to '%s' — flagging in log instead of overwriting.",
                        vnum,
                        known_title,
                        title,
                    )
                    result.ops.append(
                        {
                            "op": "flag_title_change",
                            "display_only": True,
                            "vnum": vnum,
                            "old_title": known_title,
                            "new_title": title,
                            "bot_created": bool(existing and existing.get("bot_created")),
                        }
                    )
                continue

            unexplored_exits = [
                str(e["direction"]).lower()
                for e in room_exits
                if not e.get("verified") and not e.get("blocked_reason")
            ]
            secret_exits = [
                str(e["direction"]).lower()
                for e in room_exits
                if e.get("is_secret")
            ]

            op_name = "update_room" if (existing and existing.get("bot_created")) else "add_room"
            result.ops.append(
                {
                    "op": op_name,
                    "display_only": True,
                    "vnum": vnum,
                    "title": title,
                    "area": area,
                    "user_data": {"dod_bot_created": "1"},
                    "is_dangerous": is_dangerous,
                    "has_secret": has_secret,
                    "color_role": color_spec["color_role"],
                    "color": color_spec["color"],
                    "env_id": color_spec["env_id"],
                    "rgb": list(color_spec["rgb"]),
                    "unexplored_exits": unexplored_exits,
                    "secret_exits": secret_exits,
                }
            )
            seen_titles[vnum] = title
            if self._mirrored_titles.get(vnum) != title:
                result.pending_mirrored_titles[vnum] = title
                if persist_titles:
                    self._mirrored_titles[vnum] = title
                    titles_updated = True

            for e in room_exits:
                if _parse_bool(e.get("verified"), False) and e.get("to_vnum") is not None:
                    dest_vnum = int(e["to_vnum"])
                    result.ops.append(
                        {
                            "op": "set_exit",
                            "display_only": True,
                            "from_vnum": vnum,
                            "direction": str(e["direction"]).lower(),
                            "to_vnum": dest_vnum,
                            "is_secret": _parse_bool(e.get("is_secret"), False),
                            "is_closed": _parse_bool(e.get("is_closed"), False),
                            "is_locked": _parse_bool(e.get("is_locked"), False),
                            "color": "magenta" if _parse_bool(e.get("is_secret"), False) else "default",
                        }
                    )

        if current_vnum is not None:
            result.ops.append(
                {
                    "op": "center_view",
                    "display_only": True,
                    "vnum": int(current_vnum),
                }
            )

        if persist_titles and titles_updated:
            self._persist_mirrored_titles()

        return result

    def build_batches(
        self,
        *,
        rooms: Optional[list[dict[str, Any]]] = None,
        exits: Optional[list[dict[str, Any]]] = None,
        existing_mudlet_rooms: Optional[dict[int, dict[str, Any]] | Iterable[int]] = None,
        secret_room_keys: Optional[set[str]] = None,
        current_vnum: Optional[int] = None,
        batch_size: Optional[int] = None,
        persist_titles: bool = False,
    ) -> list[dict[str, Any]]:
        built = self.build_operations(
            rooms=rooms,
            exits=exits,
            existing_mudlet_rooms=existing_mudlet_rooms,
            secret_room_keys=secret_room_keys,
            current_vnum=current_vnum,
            persist_titles=persist_titles,
        )
        return self.chunk_operations(built.ops, batch_size=batch_size)

    def chunk_operations(
        self,
        ops: list[dict[str, Any]],
        *,
        batch_size: Optional[int] = None,
    ) -> list[dict[str, Any]]:
        if not ops:
            return []
        eff_bs = self.batch_size if batch_size is None else batch_size
        size = max(1, int(eff_bs))
        chunks = [ops[i : i + size] for i in range(0, len(ops), size)]
        total = len(chunks)
        return [
            {
                "type": "map",
                "action": "map_batch",
                "display_only": True,
                "batch_index": idx,
                "total_batches": total,
                "ops": chunk,
            }
            for idx, chunk in enumerate(chunks)
        ]

    def build_room_batches(self, room_key: str, *, include_center: bool = True) -> list[dict[str, Any]]:
        room = self.db.get_room(room_key)
        if not room:
            return []
        exits = self.db.get_room_exits(room_key)
        cur_vnum = int(room["vnum"]) if include_center else None
        return self.build_batches(rooms=[room], exits=exits, current_vnum=cur_vnum, persist_titles=False)

    async def send_map_batches(
        self,
        emit_mudlet: Optional[EmitMudletFn],
        batches: list[dict[str, Any]],
        *,
        delay_between_batches: float = 0.01,
    ) -> int:
        if emit_mudlet is None or not batches:
            return 0
        sent_count = 0
        titles_updated = False
        for idx, batch in enumerate(batches):
            await emit_mudlet(batch)
            sent_count += 1
            for op in batch.get("ops") or []:
                if op.get("op") in ("add_room", "update_room") and op.get("vnum") is not None and op.get("title"):
                    vnum = int(op["vnum"])
                    title = str(op["title"]).strip()
                    if _is_valid_mudlet_room_title(title) and self._mirrored_titles.get(vnum) != title:
                        self._mirrored_titles[vnum] = title
                        titles_updated = True
            if idx + 1 < len(batches) and delay_between_batches > 0:
                await asyncio.sleep(delay_between_batches)
        if titles_updated:
            self._persist_mirrored_titles()
        return sent_count
