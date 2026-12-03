"""Vnum-based autonomous world mapper for Dawn of Demise.

Key principles:
- Rooms are keyed by `(vnum, title, area)` because vnums can be reused.
- Pathfinding (Dijkstra / A*) runs strictly over verified `room_exits`. Never moves blindly.
- Exploration uses a resumable DFS backtracking stack + flood-fill of unvisited exits,
  skipping rooms marked `dangerous = 1` or above the character's safe level.
- Closed/locked doors are detected, unlocked with inventory keys if available, and recorded.
- Hidden content scans descriptions for keywords (`secret`, `crack`, `loose`, `lever`,
  `hidden`, `recess`, `wall`) and runs only search/examine/detect commands confirmed
  in `help_topics` / `skills`.
- Desync recovery: if prompt `%r` vnum does not match expected room, stops, runs `look`,
  re-syncs state, and replans.
- Danger flags: marks room `dangerous = 1` on death or heavy HP loss (never hardcoded).
- Optional Mudlet mapper mirror emits `map_room` packets using vnum as room ID.
"""

from __future__ import annotations

import heapq
import logging
import re
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Optional

from db import BotDatabase
from parser import strip_ansi

logger = logging.getLogger("dod_mapper")

HIDDEN_KEYWORDS = (
    "secret",
    "crack",
    "loose",
    "lever",
    "hidden",
    "recess",
    "wall",
)

AREA_LEVEL_BANNER_RE = re.compile(
    r"\(avg mob level (\d+),\s*recommended (\d+)-(\d+)\)", re.IGNORECASE
)
EXITS_LINE_RE = re.compile(r"^\[Exits:\s*(.*?)\]\s*$", re.IGNORECASE)

STANDARD_DIRS = {
    "n": "north",
    "north": "north",
    "s": "south",
    "south": "south",
    "e": "east",
    "east": "east",
    "w": "west",
    "west": "west",
    "u": "up",
    "up": "up",
    "d": "down",
    "down": "down",
    "ne": "northeast",
    "northeast": "northeast",
    "nw": "northwest",
    "northwest": "northwest",
    "se": "southeast",
    "southeast": "southeast",
    "sw": "southwest",
    "southwest": "southwest",
}

OPPOSITE_DIR = {
    "north": "south",
    "south": "north",
    "east": "west",
    "west": "east",
    "up": "down",
    "down": "up",
    "northeast": "southwest",
    "southwest": "northeast",
    "northwest": "southeast",
    "southeast": "northwest",
}


@dataclass
class ParsedExit:
    direction: str
    is_closed: bool = False
    is_locked: bool = False
    door_name: Optional[str] = None


@dataclass
class ParsedRoomLook:
    title: str
    description: str
    exits: list[ParsedExit] = field(default_factory=list)
    exits_raw: str = ""
    area_hint: Optional[str] = None
    sector: Optional[str] = None
    items_seen: list[str] = field(default_factory=list)
    mobs_seen: list[str] = field(default_factory=list)
    area_banner: Optional[tuple[int, int, int]] = None  # avg, rec_min, rec_max
    unknown_lines: list[str] = field(default_factory=list)


def parse_exits_text(exits_inner: str) -> list[ParsedExit]:
    """Parse SMAUG exit list such as `north [closed] east (south) up`."""
    cleaned = exits_inner.strip()
    if not cleaned or cleaned.lower() == "none":
        return []

    tokens = cleaned.split()
    parsed: list[ParsedExit] = []
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        is_closed = False
        bare = tok.strip("()[]").lower()
        if tok.startswith("(") and tok.endswith(")"):
            is_closed = True
        canon = STANDARD_DIRS.get(bare)
        if canon:
            next_closed = False
            if i + 1 < len(tokens) and tokens[i + 1].lower() in ("[closed]", "(closed)"):
                next_closed = True
                i += 1
            parsed.append(ParsedExit(direction=canon, is_closed=is_closed or next_closed))
        i += 1
    return parsed


def parse_look_block(lines: list[str], fallback_area: str = "Unknown Area") -> ParsedRoomLook:
    """Parse a captured `look` output conservatively without inventing room formats."""
    plain_lines = [strip_ansi(l).rstrip() for l in lines if strip_ansi(l).strip()]
    if not plain_lines:
        return ParsedRoomLook(title="Unknown Room", description="", area_hint=fallback_area)

    area_banner: Optional[tuple[int, int, int]] = None
    filtered: list[str] = []
    for line in plain_lines:
        m_area = AREA_LEVEL_BANNER_RE.search(line)
        if m_area:
            area_banner = (int(m_area.group(1)), int(m_area.group(2)), int(m_area.group(3)))
            continue
        filtered.append(line)

    if not filtered:
        return ParsedRoomLook(
            title="Unknown Room",
            description="",
            area_hint=fallback_area,
            area_banner=area_banner,
        )

    title = filtered[0].strip()
    exits_idx: Optional[int] = None
    exits: list[ParsedExit] = []
    exits_raw = ""
    for idx, line in enumerate(filtered[1:], start=1):
        m_ex = EXITS_LINE_RE.match(line.strip())
        if m_ex:
            exits_idx = idx
            exits_raw = line.strip()
            exits = parse_exits_text(m_ex.group(1))
            break

    if exits_idx is not None:
        desc_lines = [l.strip() for l in filtered[1:exits_idx]]
        tail_lines = [l.strip() for l in filtered[exits_idx + 1 :]]
    else:
        desc_lines = [l.strip() for l in filtered[1:]]
        tail_lines = []

    items_seen: list[str] = []
    mobs_seen: list[str] = []
    unknown: list[str] = []
    for t in tail_lines:
        low = t.lower()
        if any(w in low for w in ("lies here", "is here on the ground", "floating here", "glowing")):
            items_seen.append(t)
        elif any(w in low for w in ("is standing here", "is resting here", "floats here", "is here")):
            mobs_seen.append(t)
        else:
            # Ambiguous trailing line: keep in items/mobs unknown bucket & log to unknown_lines
            unknown.append(t)

    return ParsedRoomLook(
        title=title,
        description=" ".join(desc_lines),
        exits=exits,
        exits_raw=exits_raw,
        area_hint=fallback_area,
        items_seen=items_seen,
        mobs_seen=mobs_seen,
        area_banner=area_banner,
        unknown_lines=unknown,
    )


def find_shortest_path(
    db: BotDatabase,
    start_room_key: str,
    goal_room_key: str,
    max_safe_level: Optional[int] = None,
    avoid_dangerous: bool = True,
) -> Optional[list[tuple[str, str]]]:
    """Dijkstra shortest path over VERIFIED exits only. Never moves blindly.

    Returns list of (direction, to_room_key) steps, or None if unreachable.
    """
    if start_room_key == goal_room_key:
        return []

    edges = db.get_all_verified_edges()
    adj: dict[str, list[dict[str, Any]]] = {}
    for e in edges:
        if e.get("is_locked"):
            continue
        if avoid_dangerous and e.get("to_dangerous"):
            continue
        rec_min = e.get("to_rec_min_level")
        if max_safe_level is not None and rec_min is not None and rec_min > max_safe_level:
            continue
        adj.setdefault(e["from_room_key"], []).append(e)

    dist: dict[str, int] = {start_room_key: 0}
    prev: dict[str, tuple[str, str]] = {}
    heap: list[tuple[int, str]] = [(0, start_room_key)]

    while heap:
        cost, cur = heapq.heappop(heap)
        if cur == goal_room_key:
            path: list[tuple[str, str]] = []
            node = goal_room_key
            while node != start_room_key:
                p_node, direction = prev[node]
                path.append((direction, node))
                node = p_node
            path.reverse()
            return path
        if cost > dist.get(cur, 10**9):
            continue
        for edge in adj.get(cur, []):
            nxt = edge["to_room_key"]
            step_cost = 2 if edge.get("is_closed") else 1
            new_cost = cost + step_cost
            if new_cost < dist.get(nxt, 10**9):
                dist[nxt] = new_cost
                prev[nxt] = (cur, edge["direction"])
                heapq.heappush(heap, (new_cost, nxt))
    return None


CommandRunnerFn = Callable[[str], Awaitable[tuple[list[str], Optional[int]]]]
EmitControlFn = Callable[[dict[str, Any]], Awaitable[None]]
IsStoppedFn = Callable[[], bool]


class WorldMapper:
    """Autonomous DFS + flood-fill world mapper with desync & danger recovery."""

    def __init__(
        self,
        db: BotDatabase,
        run_cmd: CommandRunnerFn,
        is_stopped: IsStoppedFn,
        emit_mudlet: Optional[EmitControlFn] = None,
        mirror_to_mudlet: bool = True,
    ) -> None:
        self.db = db
        self.run_cmd = run_cmd
        self.is_stopped = is_stopped
        self.emit_mudlet = emit_mudlet
        self.mirror_to_mudlet = mirror_to_mudlet

        # Load resumable DFS backtracking stack from SQLite
        self.backtrack_stack: list[str] = self.db.get_kv("mapper_backtrack_stack", [])
        self.current_room_key: Optional[str] = self.db.get_character_state().get("room_key")

    def _save_stack(self) -> None:
        self.db.set_kv("mapper_backtrack_stack", self.backtrack_stack)

    def _safe_level_limit(self) -> Optional[int]:
        lvl = self.db.get_character_state().get("level")
        if lvl is None:
            return None
        return int(lvl) + 2

    def record_combat_damage_check(
        self, room_key: Optional[str], hp_before: int, hp_after: int, hp_max: int, died: bool = False
    ) -> bool:
        """Flag room dangerous on death or heavy HP loss (>= 45% of max HP in one round)."""
        if not room_key or hp_max <= 0:
            return False
        loss = hp_before - hp_after
        if died:
            self.db.flag_room_dangerous(room_key, "character_death")
            return True
        if loss / hp_max >= 0.45:
            self.db.flag_room_dangerous(room_key, f"heavy_hp_loss:{loss}/{hp_max}")
            return True
        return False

    async def sync_current_room(self, current_area: str = "Unknown Area") -> Optional[str]:
        """Run `look`, verify prompt vnum, upsert room & exits, scan hidden keywords."""
        lines, vnum = await self.run_cmd("look")
        if self.is_stopped() or vnum is None:
            return None

        parsed = parse_look_block(lines, fallback_area=current_area)
        for unk in parsed.unknown_lines:
            self.db.log_unknown_line(unk, unk, "mapper_look", room_vnum=vnum)

        if parsed.area_banner:
            avg_lvl, rec_min, rec_max = parsed.area_banner
            self.db.upsert_area(
                name=parsed.area_hint or current_area,
                raw_line=f"(avg mob level {avg_lvl}, recommended {rec_min}-{rec_max})",
                level_range=f"{rec_min}-{rec_max}",
                avg_mob_level=avg_lvl,
                rec_min_level=rec_min,
                rec_max_level=rec_max,
            )

        area = parsed.area_hint or current_area
        collisions = self.db.detect_vnum_reuse(vnum, parsed.title, area)
        if collisions:
            logger.warning(
                "Vnum #%d reused! Current=(%s, %s), previous=%s",
                vnum,
                parsed.title,
                area,
                collisions,
            )

        room_key = self.db.upsert_room(
            vnum=vnum,
            title=parsed.title,
            area=area,
            description=parsed.description,
            exits_raw=parsed.exits_raw,
            sector=parsed.sector,
            items_seen=parsed.items_seen,
            mobs_seen=parsed.mobs_seen,
            raw_ansi_look="\n".join(lines),
            visited=True,
        )
        self.current_room_key = room_key
        self.db.update_character_vitals(
            room_vnum=vnum, room_title=parsed.title, room_area=area, room_key=room_key
        )

        for ex in parsed.exits:
            self.db.upsert_room_exit(
                from_room_key=room_key,
                direction=ex.direction,
                door_name=ex.door_name,
                is_closed=ex.is_closed,
                is_locked=ex.is_locked,
            )

        await self._scan_hidden_content(room_key, parsed.description)
        await self._mirror_mudlet_room(room_key, vnum, parsed.title, area)
        return room_key

    async def _scan_hidden_content(self, room_key: str, description: str) -> None:
        """Scan description for hidden keywords and run only verified commands/skills."""
        desc_low = description.lower()
        matched_keywords = [kw for kw in HIDDEN_KEYWORDS if kw in desc_low]
        state = self.db.get_character_state()
        char_class = state.get("class_name")

        # Skill checks: detect hidden / detect traps / search when class has them
        skill_cmds: list[str] = []
        for sk in ("detect hidden", "detect traps", "search"):
            if self.db.character_has_skill(char_class, sk):
                skill_cmds.append(sk)

        # Command-list checks: only run `search` / `examine <kw>` if verified in help_topics
        probe_cmds: list[str] = []
        if "search" in skill_cmds or self.db.has_help_topic("SEARCH"):
            if matched_keywords:
                probe_cmds.append("search")
        if matched_keywords and self.db.has_help_topic("EXAMINE"):
            for kw in matched_keywords:
                probe_cmds.append(f"examine {kw}")

        for sk in skill_cmds:
            if sk != "search":
                probe_cmds.append(sk)

        # Deduplicate preserving order
        seen: set[str] = set()
        for cmd in probe_cmds:
            if cmd in seen or self.is_stopped():
                continue
            seen.add(cmd)
            lines, _ = await self.run_cmd(cmd)
            joined = "\n".join(strip_ansi(l) for l in lines).strip()
            if not joined:
                continue
            # Check if response reveals a new exit direction
            discovered_dir: Optional[str] = None
            for d_word in OPPOSITE_DIR:
                if re.search(rf"\b{d_word}\b", joined.lower()) and any(
                    hint in joined.lower() for hint in ("secret", "hidden", "door", "passage", "exit", "opens")
                ):
                    discovered_dir = d_word
                    self.db.upsert_room_exit(
                        from_room_key=room_key,
                        direction=d_word,
                        is_secret=True,
                        discover_command=cmd,
                        verified=False,
                    )
                    break

            for kw in (matched_keywords or ["skill"]):
                self.db.record_secret_discovery(
                    room_key=room_key,
                    keyword_matched=kw,
                    command_used=cmd,
                    result_plain=joined,
                    discovered_exit_dir=discovered_dir,
                )

    async def _handle_door(self, room_key: str, exit_row: dict[str, Any], inventory_items: list[str]) -> bool:
        """Attempt to open/unlock closed or locked doors and record results."""
        direction = exit_row["direction"]
        if not exit_row.get("is_closed") and not exit_row.get("is_locked"):
            return True

        open_lines, _ = await self.run_cmd(f"open {direction}")
        open_text = " ".join(strip_ansi(l) for l in open_lines).lower()
        if "locked" in open_text:
            # Try unlock; if inventory has key candidates, try `unlock <dir>`
            unlock_lines, _ = await self.run_cmd(f"unlock {direction}")
            unlock_text = " ".join(strip_ansi(l) for l in unlock_lines).lower()
            if "click" in unlock_text or "unlock" in unlock_text and "don't have" not in unlock_text and "no key" not in unlock_text:
                open_lines2, _ = await self.run_cmd(f"open {direction}")
                open_text2 = " ".join(strip_ansi(l) for l in open_lines2).lower()
                if "open" in open_text2 or not open_text2:
                    self.db.upsert_room_exit(
                        from_room_key=room_key,
                        direction=direction,
                        is_closed=False,
                        is_locked=False,
                        key_used="inventory_key" if inventory_items else "auto",
                    )
                    return True
            self.db.upsert_room_exit(
                from_room_key=room_key,
                direction=direction,
                is_closed=True,
                is_locked=True,
                blocked_reason="locked_no_key",
            )
            return False

        self.db.upsert_room_exit(
            from_room_key=room_key,
            direction=direction,
            is_closed=False,
            is_locked=False,
        )
        return True

    async def step_move(self, direction: str, expected_to_key: Optional[str] = None) -> tuple[bool, Optional[str]]:
        """Execute one directional move and verify vnum against expected destination (desync guard)."""
        prev_key = self.current_room_key
        prev_room = self.db.get_room(prev_key) if prev_key else None
        prev_vnum = prev_room["vnum"] if prev_room else None

        lines, new_vnum = await self.run_cmd(direction)
        if self.is_stopped() or new_vnum is None:
            return False, None

        # Only inspect non-Exits lines for door-blocked messages when we stayed in the same room
        non_exit_lines = [
            strip_ansi(l) for l in lines if not EXITS_LINE_RE.match(strip_ansi(l).strip())
        ]
        non_exit_text = " ".join(non_exit_lines).lower()
        stayed_same_vnum = prev_vnum is not None and new_vnum == prev_vnum

        if stayed_same_vnum and "closed" in non_exit_text and prev_key:
            self.db.upsert_room_exit(
                from_room_key=prev_key,
                direction=direction,
                is_closed=True,
            )
            return False, prev_key

        if stayed_same_vnum and "locked" in non_exit_text and prev_key:
            self.db.upsert_room_exit(
                from_room_key=prev_key,
                direction=direction,
                is_closed=True,
                is_locked=True,
                blocked_reason="locked",
            )
            return False, prev_key

        area_hint = prev_room["area"] if prev_room else "Unknown Area"
        parsed = parse_look_block(lines, fallback_area=area_hint)
        new_key = self.db.upsert_room(
            vnum=new_vnum,
            title=parsed.title,
            area=parsed.area_hint or area_hint,
            description=parsed.description,
            exits_raw=parsed.exits_raw,
            items_seen=parsed.items_seen,
            mobs_seen=parsed.mobs_seen,
            raw_ansi_look="\n".join(lines),
            visited=True,
        )

        # Desync check: if we expected a specific known destination and landed elsewhere, stop & re-look
        if expected_to_key is not None and new_key != expected_to_key:
            logger.warning(
                "DESYNC DETECTED on '%s': expected %s, got %s. Stopping, re-looking, and replanning.",
                direction,
                expected_to_key,
                new_key,
            )
            synced_key = await self.sync_current_room(current_area=area_hint)
            self.backtrack_stack.clear()
            self._save_stack()
            return False, synced_key

        self.current_room_key = new_key
        self.db.update_character_vitals(
            room_vnum=new_vnum,
            room_title=parsed.title,
            room_area=parsed.area_hint or area_hint,
            room_key=new_key,
        )

        # Record directed verified edge from prev_key -> new_key
        if prev_key and prev_key != new_key:
            self.db.upsert_room_exit(
                from_room_key=prev_key,
                direction=direction,
                to_room_key=new_key,
                to_vnum=new_vnum,
                verified=True,
            )

        for ex in parsed.exits:
            self.db.upsert_room_exit(
                from_room_key=new_key,
                direction=ex.direction,
                door_name=ex.door_name,
                is_closed=ex.is_closed,
                is_locked=ex.is_locked,
            )

        await self._scan_hidden_content(new_key, parsed.description)
        await self._mirror_mudlet_room(new_key, new_vnum, parsed.title, parsed.area_hint or area_hint)
        return True, new_key

    async def explore(self, max_steps: int = 200, inventory_items: Optional[list[str]] = None) -> int:
        """DFS with backtracking stack + flood-fill of unvisited exits over safe rooms."""
        inv = inventory_items or []
        if not self.current_room_key:
            await self.sync_current_room()

        steps_taken = 0
        while steps_taken < max_steps and not self.is_stopped():
            cur_key = self.current_room_key
            if not cur_key:
                break

            cur_room = self.db.get_room(cur_key)
            if cur_room and cur_room.get("dangerous"):
                # Immediately try to step back along stack if current room became dangerous
                if self.backtrack_stack:
                    prev_target = self.backtrack_stack.pop()
                    self._save_stack()
                    path = find_shortest_path(self.db, cur_key, prev_target, avoid_dangerous=False)
                    if path:
                        for d, dest in path:
                            await self.step_move(d, expected_to_key=dest)
                        continue
                break

            unexplored = self.db.get_unexplored_exits_from(cur_key)
            moved = False
            for ex in unexplored:
                if self.is_stopped():
                    break
                if ex.get("is_closed") or ex.get("is_locked"):
                    opened = await self._handle_door(cur_key, ex, inv)
                    if not opened:
                        continue
                ok, dest_key = await self.step_move(ex["direction"])
                steps_taken += 1
                if ok and dest_key and dest_key != cur_key:
                    # Check safety of newly entered room before continuing deeper
                    dest_room = self.db.get_room(dest_key)
                    area_info = self.db.get_area(dest_room["area"]) if dest_room else None
                    safe_limit = self._safe_level_limit()
                    too_high = (
                        safe_limit is not None
                        and area_info is not None
                        and area_info.get("rec_min_level") is not None
                        and int(area_info["rec_min_level"]) > safe_limit
                    )
                    if dest_room and (dest_room.get("dangerous") or too_high):
                        # Retreat to cur_key via verified reverse path if available
                        back_path = find_shortest_path(self.db, dest_key, cur_key, avoid_dangerous=False)
                        if back_path:
                            for d, nxt in back_path:
                                await self.step_move(d, expected_to_key=nxt)
                        continue

                    self.backtrack_stack.append(cur_key)
                    self._save_stack()
                    moved = True
                    break

            if moved:
                continue

            # Backtrack via stack or flood-fill shortest path to nearest room with unvisited exits
            if self.backtrack_stack:
                target_key = self.backtrack_stack.pop()
                self._save_stack()
                path = find_shortest_path(
                    self.db, cur_key, target_key, max_safe_level=self._safe_level_limit(), avoid_dangerous=True
                )
                if path:
                    for d, dest in path:
                        if self.is_stopped():
                            break
                        ok, _ = await self.step_move(d, expected_to_key=dest)
                        steps_taken += 1
                        if not ok:
                            break
                    continue

            # Flood-fill fallback: find closest reachable room with unvisited exits
            candidates = self.db.find_rooms_with_unexplored_exits()
            best_path: Optional[list[tuple[str, str]]] = None
            for cand in candidates:
                if cand == cur_key:
                    continue
                p = find_shortest_path(
                    self.db, cur_key, cand, max_safe_level=self._safe_level_limit(), avoid_dangerous=True
                )
                if p is not None and (best_path is None or len(p) < len(best_path)):
                    best_path = p

            if not best_path:
                break

            for d, dest in best_path:
                if self.is_stopped():
                    break
                ok, _ = await self.step_move(d, expected_to_key=dest)
                steps_taken += 1
                if not ok:
                    break

        return steps_taken

    async def _mirror_mudlet_room(
        self, room_key: str, vnum: int, title: str, area: str
    ) -> None:
        if not self.mirror_to_mudlet or self.emit_mudlet is None:
            return
        exits = self.db.get_room_exits(room_key)
        exit_map: dict[str, int] = {}
        for e in exits:
            if e.get("to_vnum") is not None:
                exit_map[e["direction"]] = int(e["to_vnum"])
        await self.emit_mudlet(
            {
                "action": "map_room",
                "vnum": vnum,
                "title": title,
                "area": area,
                "exits": exit_map,
            }
        )
