"""Vnum-based autonomous world mapper for Dawn of Demise (Python 3.10+ stdlib only).

All commands are routed strictly through CommandGate:
- Refused moves are flagged blocked in `room_exits` and NEVER retried blindly.
- Rooms are keyed by `(vnum, title, area)` to guard against vnum reuse.
- Pathfinding (Dijkstra) runs strictly over verified, unblocked exits.
- Exploration uses resumable DFS + flood-fill over safe rooms/areas.
- Doors & locks are opened/unlocked using inventory keys and recorded.
- Hidden content probes ONLY search/examine/detect commands confirmed in DB.
- Desync detection stops, runs `look`, and replans.
"""

from __future__ import annotations

import hashlib
import heapq
import logging
import re
import zlib
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Optional

from dod_bot_pkg.command_gate import CommandGate, FailedActionError
from dod_bot_pkg.db import BotDatabase
from dod_bot_pkg.mudlet_map import MudletMapBuilder
from dod_bot_pkg.parser import (
    AMBIENT_ROOM_RE,
    COMMAND_FAILURE_LINE_RE,
    HUNGER_LINES,
    MOB_ARRIVAL_RE,
    MOB_BENIGN_PRESENCE_RE,
    MOB_DEPARTURE_RE,
    MOB_GREETING_RE,
    MOB_TELL_RE,
    SPELL_AFFECT_RE,
    THIRST_LINES,
    strip_ansi,
)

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
EXITS_LINE_RE = re.compile(r"^\[?\s*Exits:\s*(.*?)\]?\s*$", re.IGNORECASE)
CLERK_MOB_RE = re.compile(
    r"\b(?:quest\s+clerk|guild\s+clerk|bounty\s+clerk|errand\s+clerk|questmaster|quest\s+master|clerk)\b",
    re.IGNORECASE,
)


def synthetic_room_vnum(area: str, title: str, exits_raw: str = "") -> int:
    """Deterministic positive 31-bit integer ID for mortal no-%r rooms."""
    key = f"{(area or '').strip()}::{(title or '').strip()}::{(exits_raw or '').strip()}"
    crc = zlib.crc32(key.encode("utf-8")) & 0x3FFFFFFF
    return 1_000_000_000 + crc


def normalize_area_name(name: str) -> str:
    """Normalize DoD area strings like 'area Hobgoblin Keep (By Minex/Tank)' -> 'Hobgoblin Keep'."""
    s = strip_ansi(str(name or "")).strip()
    s = re.sub(r"\s*\(By\s+[^)]+\)\s*[.:!\"']*$", "", s, flags=re.IGNORECASE).strip()
    s = re.sub(r"^area\s+", "", s, flags=re.IGNORECASE).strip()
    s = re.sub(r"\s*\(By\s+[^)]+\)\s*[.:!\"']*$", "", s, flags=re.IGNORECASE).strip()
    return s.strip(" .:-\"'")


def parse_where_area(lines: list[str], db: Optional[BotDatabase] = None) -> Optional[str]:
    """Parse area name from live `where` output without guessing."""
    plain_lines = [strip_ansi(l).strip() for l in lines if strip_ansi(l).strip()]
    for line in plain_lines:
        for pat in (
            r"^Players\s+(?:near\s+you\s+)?in\s+(?:area\s+)?([^:\n]+?)\s*:\s*$",
            r"^You\s+are\s+(?:currently\s+)?in\s+(?:area\s+)?([^.\n!]+?)(?:[.\n!]|$)",
            r"^Area\s*:\s*(.+?)\s*$",
        ):
            m = re.match(pat, line, re.IGNORECASE)
            if m:
                cand = normalize_area_name(m.group(1))
                if cand and cand.lower() not in ("the area", "this area"):
                    return cand
    if db is not None:
        known = [str(r["name"]) for r in db.conn.execute("SELECT name FROM areas").fetchall()]
        joined_low = " ".join(plain_lines).lower()
        for area_name in sorted(known, key=len, reverse=True):
            norm = normalize_area_name(area_name)
            if area_name.lower() in joined_low or (norm and norm.lower() in joined_low):
                return norm or area_name
    return None


def extract_clerk_phrase(text: str) -> Optional[str]:
    """Extract exact requested phrase from clerk room/speech text; return None if unparseable."""
    clean = strip_ansi(text).strip()
    if not clean:
        return None
    lines = [l.strip() for l in clean.splitlines() if l.strip()]
    search_pool = [
        l
        for l in lines
        if re.search(
            r"\b(?:clerk|questmaster|quest\s+master|says?|asks?|tells?|speak|repeat|utter|phrase)\b",
            l,
            re.IGNORECASE,
        )
    ] or lines
    joined = " ".join(search_pool)

    # 1. Explicit cue followed by quoted phrase
    m_cue_dq = re.search(
        r'\b(?:say|speak|repeat|utter|phrase(?:\s+is)?|type)\b[^.\n"\']*?"([^"]{2,120})"',
        joined,
        re.IGNORECASE,
    )
    if m_cue_dq:
        cand = m_cue_dq.group(1).strip().strip(".,!?")
        if cand.lower().startswith("say "):
            cand = cand[4:].strip()
        if len(cand) >= 2:
            return cand

    m_cue_sq = re.search(
        r"\b(?:say|speak|repeat|utter|phrase(?:\s+is)?|type)\b[^.\n\"']*?'([^']{2,120})'",
        joined,
        re.IGNORECASE,
    )
    if m_cue_sq:
        cand = m_cue_sq.group(1).strip().strip(".,!?")
        if cand.lower().startswith("say "):
            cand = cand[4:].strip()
        if len(cand) >= 2:
            return cand

    # 2. Inner nested quotes inside outer speech quotes
    m_nested_dq = re.search(r"'[^']*\"([^\"]{2,120})\"[^']*'", joined)
    if m_nested_dq:
        cand = m_nested_dq.group(1).strip()
        if len(cand) >= 2:
            return cand

    m_nested_sq = re.search(r'"[^"]*\'([^\']{2,120})\'[^"]*"', joined)
    if m_nested_sq:
        cand = m_nested_sq.group(1).strip()
        if len(cand) >= 2:
            return cand

    # 3. Unquoted clause after imperative "say <phrase>"
    stripped_prefix = re.sub(
        r"^.*?\b(?:says?|asks?|tells?\s+you)\b[,:\s]*",
        "",
        joined,
        count=1,
        flags=re.IGNORECASE,
    )
    stripped_prefix = stripped_prefix.strip().strip("\"'")
    m_unq = re.search(
        r"\bsay\s+([A-Za-z0-9][A-Za-z0-9' -]{1,100}?)(?=\s+(?:to\s+me|if\s+you|when\s+you|for\s+a\s+quest|for\s+work|to\s+begin|to\s+receive)\b|[.!?\n,;\"']|$)",
        stripped_prefix,
        re.IGNORECASE,
    )
    if m_unq:
        cand = m_unq.group(1).strip().strip("\"'.,!?")
        if len(cand) >= 2:
            return cand

    return None


def detect_quest_clerk_info(
    lines: list[str], parsed: Optional[ParsedRoomLook] = None
) -> Optional[dict[str, Any]]:
    """Detect whether a room look output contains a quest clerk & optional phrase."""
    plain_lines = [strip_ansi(l).strip() for l in lines if strip_ansi(l).strip()]
    joined = "\n".join(plain_lines)
    mob_name: Optional[str] = None
    if parsed is not None:
        for mob_line in parsed.mobs_seen:
            if CLERK_MOB_RE.search(mob_line):
                mob_name = re.sub(
                    r"\s+(?:is standing here|is resting here|floats here|is here).*$",
                    "",
                    mob_line,
                    flags=re.IGNORECASE,
                ).strip(" .")
                break
    if mob_name is None:
        for l in plain_lines:
            if CLERK_MOB_RE.search(l):
                m_mob = re.match(r"^([^,.:]+?\b(?:clerk|questmaster|quest\s+master)\b[^,.:]*)", l, re.IGNORECASE)
                mob_name = m_mob.group(1).strip() if m_mob else "quest clerk"
                break
    if mob_name is None:
        return None

    phrase = extract_clerk_phrase(joined)
    return {
        "mob_name": mob_name,
        "trigger_text": joined,
        "requested_phrase": phrase,
    }

STANDARD_DIRS = {
    "n": "north", "north": "north",
    "s": "south", "south": "south",
    "e": "east", "east": "east",
    "w": "west", "west": "west",
    "u": "up", "up": "up",
    "d": "down", "down": "down",
    "ne": "northeast", "northeast": "northeast",
    "nw": "northwest", "northwest": "northwest",
    "se": "southeast", "southeast": "southeast",
    "sw": "southwest", "southwest": "southwest",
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
    area_banner: Optional[tuple[int, int, int]] = None
    unknown_lines: list[str] = field(default_factory=list)


def parse_exits_text(exits_inner: str) -> list[ParsedExit]:
    cleaned = exits_inner.strip()
    if not cleaned or cleaned.lower() == "none":
        return []
    tokens = cleaned.split()
    parsed: list[ParsedExit] = []
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        raw_no_punct = tok.rstrip(".,;:")
        is_closed = (tok.startswith("(") and tok.endswith(")")) or (
            raw_no_punct.startswith("(") and raw_no_punct.endswith(")")
        )
        bare = re.sub(r"[^a-z]", "", tok.lower())
        canon = STANDARD_DIRS.get(bare)
        if canon:
            next_closed = False
            if i + 1 < len(tokens) and tokens[i + 1].rstrip(".,;:").lower() in ("[closed]", "(closed)"):
                next_closed = True
                i += 1
            parsed.append(ParsedExit(direction=canon, is_closed=is_closed or next_closed))
        i += 1
    return parsed


def _is_non_room_interleaved_line(line: str) -> bool:
    s = line.strip()
    if not s:
        return True
    if (
        MOB_ARRIVAL_RE.match(s)
        or MOB_DEPARTURE_RE.match(s)
        or AMBIENT_ROOM_RE.match(s)
        or MOB_GREETING_RE.match(s)
        or MOB_TELL_RE.match(s)
        or COMMAND_FAILURE_LINE_RE.match(s)
        or SPELL_AFFECT_RE.match(s)
        or s in HUNGER_LINES
        or s in THIRST_LINES
    ):
        return True
    return False


def parse_look_block(lines: list[str], fallback_area: str = "Unknown Area") -> ParsedRoomLook:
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
        if _is_non_room_interleaved_line(line):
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
    # If the very first line itself is an Exits line, avoid using it as a room title
    if exits_idx is None and EXITS_LINE_RE.match(title):
        m_ex0 = EXITS_LINE_RE.match(title)
        title = "Unknown Room"
        exits_idx = 0
        exits_raw = filtered[0].strip()
        exits = parse_exits_text(m_ex0.group(1)) if m_ex0 else []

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
        if AMBIENT_ROOM_RE.match(t):
            continue
        if any(w in low for w in ("lies here", "is here on the ground", "floating here", "glowing")):
            items_seen.append(t)
        elif MOB_BENIGN_PRESENCE_RE.match(t) or any(
            w in low
            for w in (
                "is standing here",
                "is resting here",
                "floats here",
                "is here",
                "stands here",
                "ready to attack",
                "forging weapons",
            )
        ):
            mobs_seen.append(t)
        else:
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
    room_safety_fn: Optional[Callable[[str], bool]] = None,
    char_level: Optional[int] = None,
    ankheg_min_level: int = 25,
    *,
    now_utc: Optional[float] = None,
    allow_conditional_reprobe: bool = True,
    reprobe_cost: int = 500,
) -> Optional[list[tuple[str, str]]]:
    """Dijkstra shortest path over edge-cached verified exits.

    Excludes permanently blocked exits unconditionally, allows openable closed
    doors at cost 2, and prefers verified open routes (`cost 1`) over conditional
    reprobe routes (`reprobe_cost`) when both exist.
    """
    if start_room_key == goal_room_key:
        return []

    eff_level = char_level
    if eff_level is None:
        eff_level = db.get_character_state().get("level")

    adj_raw, room_meta = db.get_verified_adjacency()
    below_ankheg = eff_level is None or int(eff_level) < int(ankheg_min_level)
    eval_ctx: Optional[dict[str, Any]] = None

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
        cur_is_yigos = bool((room_meta.get(cur) or {}).get("is_yigos"))
        for edge in adj_raw.get(cur, ()):
            has_block = bool(
                edge.get("is_permanent")
                or edge.get("is_locked")
                or edge.get("blocked_reason")
                or edge.get("failure_category")
            )
            if not has_block:
                step_cost = 2 if edge.get("is_closed") else 1
            else:
                if edge.get("is_permanent"):
                    continue
                cat = str(edge.get("failure_category") or "").strip().lower()
                if cat == "closed_door" or (
                    edge.get("is_closed")
                    and not edge.get("is_locked")
                    and edge.get("blocked_reason") in (None, "door_closed", "closed_door")
                ):
                    step_cost = 2
                else:
                    if not allow_conditional_reprobe:
                        continue
                    if eval_ctx is None:
                        eval_ctx = dict(db.get_exit_evaluation_context())
                        if eff_level is not None:
                            eval_ctx["level"] = int(eff_level)
                    rep = db.evaluate_exit_reprobe(edge, context=eval_ctx, now_utc=now_utc)
                    if not rep["should_reprobe"]:
                        continue
                    if rep.get("trigger") == "closed_door":
                        step_cost = 2
                    elif cat == "temporary_failure":
                        step_cost = 3
                    else:
                        step_cost = max(2, int(reprobe_cost))

            nxt = edge["to_room_key"]
            if avoid_dangerous:
                if cur_is_yigos and below_ankheg and str(edge.get("direction") or "").lower() == "east":
                    if room_safety_fn is None or not room_safety_fn(nxt):
                        continue
                if edge.get("to_dangerous") or edge.get("to_aggro_on_entry"):
                    if room_safety_fn is None or not room_safety_fn(nxt):
                        continue
            rec_min = edge.get("to_rec_min_level")
            if max_safe_level is not None and rec_min is not None and rec_min > max_safe_level:
                continue
            new_cost = cost + step_cost
            if new_cost < dist.get(nxt, 10**9):
                dist[nxt] = new_cost
                prev[nxt] = (cur, edge["direction"])
                heapq.heappush(heap, (new_cost, nxt))
    return None


EmitControlFn = Callable[[dict[str, Any]], Awaitable[None]]
IsStoppedFn = Callable[[], bool]


class WorldMapper:
    """Autonomous DFS + flood-fill world mapper routed exclusively through CommandGate."""

    def __init__(
        self,
        db: BotDatabase,
        gate: CommandGate,
        is_stopped: Optional[IsStoppedFn] = None,
        emit_mudlet: Optional[EmitControlFn] = None,
        mirror_to_mudlet: bool = True,
        clock: Optional[Callable[[], float]] = None,
        wall_clock: Optional[Callable[[], float]] = None,
        bosses: Optional[Any] = None,
        ankheg_min_level: int = 25,
        catalogue: Optional[Any] = None,
        area_readiness: Optional[Any] = None,
    ) -> None:
        self.db = db
        self.gate = gate
        self.is_stopped = is_stopped or (lambda: False)
        self.emit_mudlet = emit_mudlet
        self.mirror_to_mudlet = mirror_to_mudlet
        self.bosses = bosses
        self.ankheg_min_level = int(ankheg_min_level)
        self.catalogue = catalogue
        self.area_readiness = area_readiness
        import time as _time
        self._clock = clock or _time.monotonic
        self._wall_clock = wall_clock
        self.map_builder = MudletMapBuilder(self.db)

        self.backtrack_stack: list[str] = self.db.get_kv("mapper_backtrack_stack", [])
        self.current_room_key: Optional[str] = self.db.get_character_state().get("room_key")
        self.last_stop_reason: Optional[str] = None

    def _now_utc(self) -> float:
        import time as _time
        if self._wall_clock is not None:
            return float(self._wall_clock())
        if self._clock is not _time.monotonic:
            raw = float(self._clock())
            return raw if raw >= 1_000_000_000.0 else (1_700_000_000.0 + raw)
        return _time.time()

    def _log_floor_items(self, items_seen: list[str], room_key: str) -> None:
        if self.catalogue is None or not hasattr(self.catalogue, "log_item_encounter"):
            return
        for raw_line in items_seen:
            clean = strip_ansi(raw_line).strip()
            # Extract item name from common ground descriptions
            name = re.sub(
                r"\s+(?:lies here|is here on the ground|is floating here|glows here).*$",
                "",
                clean,
                flags=re.IGNORECASE,
            ).strip(" .")
            if name:
                self.catalogue.log_item_encounter(
                    name,
                    source="floor",
                    origin_room_key=room_key,
                    enqueue_identify=True,
                )

    def _is_room_enterable(self, room_key: str) -> bool:
        if self.bosses is not None and hasattr(self.bosses, "is_room_safe_to_enter"):
            ok, _ = self.bosses.is_room_safe_to_enter(room_key)
            return ok
        room = self.db.get_room(room_key)
        return not (room and (room.get("dangerous") or room.get("aggro_on_entry")))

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

    async def _run_via_gate(
        self, cmd: str, cooldown_key: Optional[str] = None
    ) -> tuple[bool, str, list[str], Optional[int]]:
        if self.is_stopped():
            return False, "stopped", [], self.db.get_character_state().get("room_vnum")
        try:
            res = await self.gate.send(cmd, cooldown_key=cooldown_key)
        except FailedActionError as exc:
            vnum = self.db.get_character_state().get("room_vnum")
            return False, str(exc), [], vnum
        vnum = self.db.get_character_state().get("room_vnum")
        return res.outcome == "ok", res.outcome, res.lines, vnum

    async def _resolve_area_via_where(self, fallback_area: str) -> str:
        """Query `where` via CommandGate only when verified in command_registry."""
        if not self.db.is_command_verified("where"):
            return fallback_area
        ok_w, _, w_lines, _ = await self._run_via_gate(
            "where", cooldown_key="mapper:where"
        )
        if not ok_w or not w_lines:
            return fallback_area
        found = parse_where_area(w_lines, self.db)
        return found or fallback_area

    async def sync_current_room(
        self, current_area: str = "Unknown Area", *, skip_if_known: bool = False
    ) -> Optional[str]:
        if skip_if_known:
            st = self.db.get_character_state()
            p_vnum = st.get("room_vnum")
            p_key = st.get("room_key")
            if p_vnum is not None and p_key:
                existing = self.db.get_room(p_key)
                if existing and existing.get("visited") and int(existing["vnum"]) == int(p_vnum):
                    self.current_room_key = p_key
                    return p_key
            if p_vnum is not None:
                matches = [r for r in self.db.get_rooms_by_vnum(int(p_vnum)) if r.get("visited")]
                if len(matches) == 1:
                    self.current_room_key = matches[0]["room_key"]
                    self.db.update_character_vitals(
                        room_key=matches[0]["room_key"],
                        room_title=matches[0]["title"],
                        room_area=matches[0]["area"],
                    )
                    return matches[0]["room_key"]

        ok, _, lines, vnum = await self._run_via_gate("look", cooldown_key="mapper:look")
        if self.is_stopped() or not ok:
            return None

        joined_look_low = "\n".join(strip_ansi(l).strip().lower() for l in (lines or []))
        debuffs = [str(d).strip().lower() for d in (self.db.get_kv("active_debuffs", []) or [])]
        if (
            "you can't see a thing" in joined_look_low
            or "it is pitch black" in joined_look_low
            or ("blind" in debuffs and "exits:" not in joined_look_low)
        ):
            logger.debug("Skipping room overwrite during blind/pitch-black look output.")
            return self.current_room_key

        parsed = parse_look_block(lines, fallback_area=current_area)
        st_after = self.db.get_character_state()
        cur_room_row = self.db.get_room(self.current_room_key) if self.current_room_key else None
        is_synthetic = (vnum is None) or (
            int(st_after.get("prompt_has_vnum") or 0) == 0
            and bool(cur_room_row and cur_room_row.get("is_synthetic_vnum"))
        )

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

        area = normalize_area_name(parsed.area_hint or current_area) or "Unknown Area"
        if is_synthetic:
            existing_syn = self.db.conn.execute(
                """
                SELECT area, vnum FROM rooms
                WHERE is_synthetic_vnum = 1 AND title = ? AND COALESCE(exits_raw, '') = ?
                LIMIT 1
                """,
                (parsed.title, parsed.exits_raw or ""),
            ).fetchone()
            if existing_syn and parsed.area_banner is None:
                area = normalize_area_name(str(existing_syn["area"])) or str(existing_syn["area"])
                eff_vnum = int(existing_syn["vnum"])
            else:
                if parsed.area_banner is None and (not current_area or current_area == "Unknown Area"):
                    area = normalize_area_name(await self._resolve_area_via_where(area)) or area
                eff_vnum = synthetic_room_vnum(area, parsed.title, parsed.exits_raw)
        else:
            existing_by_vnum = self.db.get_rooms_by_vnum(int(vnum))
            known_areas = [
                normalize_area_name(str(r["area"]))
                for r in existing_by_vnum
                if r.get("area") and str(r["area"]) != "Unknown Area" and normalize_area_name(str(r["area"]))
            ]
            if parsed.area_banner is None:
                if known_areas and (not area or area == "Unknown Area"):
                    area = known_areas[0]
                elif not known_areas:
                    area = normalize_area_name(await self._resolve_area_via_where(area)) or area
            eff_vnum = int(vnum)

        provisional_key = f"{eff_vnum}::{parsed.title}::Unknown Area"
        target_key = f"{eff_vnum}::{parsed.title}::{area}"

        for unk in parsed.unknown_lines:
            self.db.log_unknown_line(unk, unk, "mapper_look", room_vnum=eff_vnum)

        room_key = self.db.upsert_room(
            vnum=eff_vnum,
            title=parsed.title,
            area=area,
            description=parsed.description,
            exits_raw=parsed.exits_raw,
            sector=parsed.sector,
            items_seen=parsed.items_seen,
            mobs_seen=parsed.mobs_seen,
            raw_ansi_look="\n".join(lines),
            visited=True,
            is_synthetic_vnum=is_synthetic,
        )

        if area and area != "Unknown Area" and provisional_key != room_key and self.db.get_room(provisional_key) is not None:
            self.db.conn.execute(
                "UPDATE OR IGNORE room_exits SET from_room_key = ? WHERE from_room_key = ?",
                (room_key, provisional_key),
            )
            self.db.conn.execute(
                "DELETE FROM room_exits WHERE from_room_key = ?",
                (provisional_key,),
            )
            self.db.conn.execute(
                "UPDATE OR IGNORE room_exits SET to_room_key = ? WHERE to_room_key = ?",
                (room_key, provisional_key),
            )
            for tbl, col in (
                ("floor_items", "room_key"),
                ("quest_givers", "room_key"),
                ("regeneration_rooms", "room_key"),
            ):
                try:
                    self.db.conn.execute(
                        f"UPDATE OR IGNORE {tbl} SET {col} = ? WHERE {col} = ?",
                        (room_key, provisional_key),
                    )
                    self.db.conn.execute(
                        f"DELETE FROM {tbl} WHERE {col} = ?",
                        (provisional_key,),
                    )
                except Exception:
                    pass
            self.db.conn.execute("DELETE FROM rooms WHERE room_key = ?", (provisional_key,))
            self.db.conn.commit()
            self.db.invalidate_edges_cache()

        collisions = self.db.detect_vnum_reuse(eff_vnum, parsed.title, area)
        if collisions:
            logger.warning("Vnum #%d reused! Current=(%s, %s), prev=%s", eff_vnum, parsed.title, area, collisions)
        self.current_room_key = room_key
        self.db.update_character_vitals(
            room_vnum=eff_vnum, room_title=parsed.title, room_area=area, room_key=room_key
        )

        for ex in parsed.exits:
            self.db.upsert_room_exit(
                from_room_key=room_key,
                direction=ex.direction,
                door_name=ex.door_name,
                is_closed=ex.is_closed,
                is_locked=ex.is_locked,
            )

        self._log_floor_items(parsed.items_seen, room_key)
        await self._scan_hidden_content(room_key, parsed.description)
        self._record_clerk_if_present(room_key, area, lines, parsed, vnum=eff_vnum)
        await self._mirror_mudlet_room(room_key, eff_vnum, parsed.title, area)
        return room_key

    def _record_clerk_if_present(
        self,
        room_key: str,
        area: str,
        lines: list[str],
        parsed: ParsedRoomLook,
        *,
        vnum: Optional[int] = None,
    ) -> Optional[dict[str, Any]]:
        info = detect_quest_clerk_info(lines, parsed)
        if not info:
            return None
        self.db.upsert_quest_giver(
            room_key=room_key,
            mob_name=info["mob_name"],
            area=area,
            trigger_text=info["trigger_text"],
            requested_phrase=info["requested_phrase"],
        )
        if not info["requested_phrase"]:
            self.db.log_unknown_line(
                raw_ansi="\n".join(lines),
                plain_text=info["trigger_text"],
                context_mode="quest_clerk_unparsed_phrase",
                room_vnum=vnum,
            )
        return info

    def find_nearest_safe_quest_hub(
        self,
        start_room_key: Optional[str] = None,
        *,
        max_safe_level: Optional[int] = None,
    ) -> Optional[tuple[dict[str, Any], list[tuple[str, str]]]]:
        start = start_room_key or self.current_room_key or self.db.get_character_state().get("room_key")
        if not start:
            return None
        st = self.db.get_character_state()
        char_lvl = int(st["level"]) if st.get("level") is not None else None
        now_utc = self._now_utc()
        safe_lvl = max_safe_level if max_safe_level is not None else self._safe_level_limit()
        hubs = self.db.get_quest_hub_rooms()
        best: Optional[tuple[dict[str, Any], list[tuple[str, str]]]] = None
        for hub in hubs:
            path = find_shortest_path(
                self.db,
                start,
                hub["room_key"],
                max_safe_level=safe_lvl,
                avoid_dangerous=True,
                char_level=char_lvl,
                now_utc=now_utc,
            )
            if path is not None and (best is None or len(path) < len(best[1])):
                best = (hub, path)
        return best

    async def _scan_hidden_content(self, room_key: str, description: str) -> None:
        desc_norm = re.sub(r"\s+", " ", (description or "").strip())
        desc_sig = hashlib.sha1(desc_norm.encode("utf-8")).hexdigest()[:16]
        scanned_rooms = dict(self.db.get_kv("mapper_hidden_scanned_rooms", {}) or {})
        if scanned_rooms.get(room_key) == desc_sig:
            return

        invalid_cmds = {
            str(c).strip().lower()
            for c in (self.db.get_kv("mapper_invalid_hidden_cmds", []) or [])
            if str(c).strip()
        }

        desc_low = description.lower()
        matched_keywords = [kw for kw in HIDDEN_KEYWORDS if kw in desc_low]
        state = self.db.get_character_state()
        char_class = state.get("class_name")

        skill_cmds: list[str] = []
        for sk in ("detect hidden", "detect traps", "search"):
            if self.db.character_has_skill(char_class, sk):
                skill_cmds.append(sk)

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

        seen: set[str] = set()
        for cmd in probe_cmds:
            cmd_low = cmd.strip().lower()
            if cmd_low in seen or cmd_low in invalid_cmds or self.is_stopped():
                continue
            seen.add(cmd_low)
            ok, outcome_str, lines, _ = await self._run_via_gate(
                cmd, cooldown_key=f"mapper:hidden:{room_key}:{cmd}"
            )
            joined = "\n".join(strip_ansi(l) for l in lines).strip()
            joined_low = joined.lower()
            if not ok:
                if outcome_str == "failed" and (
                    not cmd_low.startswith("examine ")
                ) and any(
                    tok in joined_low
                    for tok in (
                        "invalid command",
                        "what?",
                        "huh?",
                        "don't know",
                        "do not know",
                    )
                ):
                    invalid_cmds.add(cmd_low)
                    self.db.set_kv("mapper_invalid_hidden_cmds", sorted(invalid_cmds))
                continue
            if not joined:
                continue
            if CommandGate.match_failure_phrase(lines) is not None or any(
                err in joined_low
                for err in (
                    "invalid command",
                    "what?",
                    "huh?",
                    "you do not see",
                    "you don't see",
                    "you find nothing",
                    "nothing unusual",
                )
            ):
                if (not cmd_low.startswith("examine ")) and any(
                    tok in joined_low for tok in ("invalid command", "what?", "huh?")
                ):
                    invalid_cmds.add(cmd_low)
                    self.db.set_kv("mapper_invalid_hidden_cmds", sorted(invalid_cmds))
                continue

            discovered_dir: Optional[str] = None
            for d_word in OPPOSITE_DIR:
                if re.search(rf"\b{d_word}\b", joined_low) and any(
                    hint in joined_low
                    for hint in ("secret", "hidden", "door", "passage", "exit", "opens")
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

        scanned_rooms[room_key] = desc_sig
        self.db.set_kv("mapper_hidden_scanned_rooms", scanned_rooms)

    async def _handle_door(
        self,
        room_key: str,
        exit_row: dict[str, Any],
        inventory_items: list[str],
        *,
        max_unlock_tries: int = 3,
        preferred_key: Optional[str] = None,
    ) -> bool:
        direction = exit_row["direction"]
        if not exit_row.get("is_closed") and not exit_row.get("is_locked"):
            return True

        ok, _, open_lines, _ = await self._run_via_gate(
            f"open {direction}", cooldown_key=f"mapper:open:{room_key}:{direction}"
        )
        if not ok:
            return False
        open_text = " ".join(strip_ansi(l) for l in open_lines).lower()
        if "alas, you cannot go that way" in open_text or "you cannot go that way" in open_text:
            self.db.record_exit_failure(
                room_key,
                direction,
                open_lines,
                now_utc=self._now_utc(),
            )
            return False

        if "locked" in open_text or exit_row.get("is_locked"):
            attempts_map = self.db.get_kv("door_unlock_attempts", {}) or {}
            door_id = f"{room_key}::{direction.lower()}"
            tries_so_far = int(attempts_map.get(door_id, 0))
            unlocked = False
            key_label = preferred_key or ("inventory_key" if inventory_items else "auto")

            while tries_so_far < max_unlock_tries and not self.is_stopped():
                tries_so_far += 1
                attempts_map[door_id] = tries_so_far
                self.db.set_kv("door_unlock_attempts", attempts_map)
                ok_u, _, unlock_lines, _ = await self._run_via_gate(
                    f"unlock {direction}",
                    cooldown_key=f"mapper:unlock:{room_key}:{direction}:{tries_so_far}",
                )
                unlock_text = " ".join(strip_ansi(l) for l in unlock_lines).lower()
                if ok_u and (
                    "click" in unlock_text
                    or (
                        "unlock" in unlock_text
                        and "don't have" not in unlock_text
                        and "doesn't fit" not in unlock_text
                        and "no key" not in unlock_text
                        and "lack the key" not in unlock_text
                    )
                ):
                    unlocked = True
                    break

            if unlocked:
                ok_o2, _, open_lines2, _ = await self._run_via_gate(
                    f"open {direction}", cooldown_key=f"mapper:open2:{room_key}:{direction}"
                )
                open_text2 = " ".join(strip_ansi(l) for l in open_lines2).lower()
                if ok_o2 and (
                    "you open the door" in open_text2
                    or "open" in open_text2
                    or not open_text2
                ):
                    self.db.upsert_room_exit(
                        from_room_key=room_key,
                        direction=direction,
                        is_closed=False,
                        is_locked=False,
                        key_used=key_label,
                        clear_failure=True,
                    )
                    return True

            self.db.record_exit_failure(
                room_key,
                direction,
                open_lines if "locked" in open_text else ["The door is locked."],
                fallback_outcome="locked_door",
                reason_override="locked_no_key",
                is_closed=True,
                is_locked=True,
                now_utc=self._now_utc(),
            )
            return False

        if (
            "you open the door" in open_text
            or "you open" in open_text
            or "already open" in open_text
            or not open_text
        ):
            self.db.upsert_room_exit(
                from_room_key=room_key,
                direction=direction,
                is_closed=False,
                is_locked=False,
                clear_failure=True,
            )
            return True

        return False

    async def find_and_open_locked_door_with_key(
        self,
        *,
        key_name: str = "a black key",
        area: Optional[str] = "Hobgoblin Keep",
        max_tries_per_door: int = 3,
    ) -> dict[str, Any]:
        """Try `unlock <dir>` on closed/locked doors in area (<=3 tries/door) using held key."""
        if not self.current_room_key:
            await self.sync_current_room(skip_if_known=True)
        cur_key = self.current_room_key
        if not cur_key:
            return {"opened": False, "reason": "no_current_room"}

        params: list[Any] = []
        area_clause = ""
        if area:
            area_clause = "AND LOWER(r.area) = LOWER(?)"
            params.append(area.strip())

        rows = [
            dict(r)
            for r in self.db.conn.execute(
                f"""
                SELECT e.*, r.area
                FROM room_exits e
                JOIN rooms r ON r.room_key = e.from_room_key
                WHERE (e.is_closed = 1 OR e.is_locked = 1)
                  AND (e.blocked_reason IS NULL OR e.blocked_reason LIKE 'locked%')
                  {area_clause}
                ORDER BY e.is_locked DESC, e.id ASC
                """,
                tuple(params),
            ).fetchall()
        ]
        if not rows:
            return {"opened": False, "reason": "no_candidate_doors"}

        attempts_map = self.db.get_kv("door_unlock_attempts", {}) or {}
        for ex in rows:
            from_key = ex["from_room_key"]
            direction = ex["direction"]
            door_id = f"{from_key}::{direction.lower()}"
            if int(attempts_map.get(door_id, 0)) >= max_tries_per_door:
                continue
            if self.current_room_key != from_key:
                st_door = self.db.get_character_state()
                char_lvl = int(st_door["level"]) if st_door.get("level") is not None else None
                path = find_shortest_path(
                    self.db,
                    self.current_room_key,
                    from_key,
                    avoid_dangerous=True,
                    char_level=char_lvl,
                    ankheg_min_level=self.ankheg_min_level,
                    now_utc=self._now_utc(),
                )
                if path is None:
                    continue
                for d, dest in path:
                    ok_m, _ = await self.step_move(d, expected_to_key=dest)
                    if not ok_m:
                        break
                if self.current_room_key != from_key:
                    continue

            opened = await self._handle_door(
                from_key,
                ex,
                [key_name],
                max_unlock_tries=max_tries_per_door,
                preferred_key=key_name,
            )
            if opened:
                return {
                    "opened": True,
                    "room_key": from_key,
                    "direction": direction,
                    "key_used": key_name,
                }

        return {"opened": False, "reason": "no_door_unlocked"}

    async def step_move(
        self, direction: str, expected_to_key: Optional[str] = None
    ) -> tuple[bool, Optional[str]]:
        """Execute one directional move strictly through CommandGate."""
        move_start = self._clock()
        prev_key = self.current_room_key
        prev_room = self.db.get_room(prev_key) if prev_key else None
        prev_vnum = prev_room["vnum"] if prev_room else None

        ok, outcome, lines, new_vnum = await self._run_via_gate(
            direction, cooldown_key=f"mapper:move:{prev_key}:{direction}"
        )
        if self.is_stopped():
            return False, None
        has_exits_line = any(EXITS_LINE_RE.match(strip_ansi(l).strip()) for l in lines)
        non_exit_lines = [
            strip_ansi(l) for l in lines if not EXITS_LINE_RE.match(strip_ansi(l).strip())
        ]
        non_exit_text = " ".join(non_exit_lines).strip()
        non_exit_low = non_exit_text.lower()

        st_after = self.db.get_character_state()
        synthetic_mode = (new_vnum is None) or (
            int(st_after.get("prompt_has_vnum") or 0) == 0
            and bool(prev_room and prev_room.get("is_synthetic_vnum"))
        )
        stayed_same_vnum = (not synthetic_mode) and (prev_vnum is not None and new_vnum == prev_vnum)

        if not ok or outcome in ("refused_move", "failed"):
            if prev_key and outcome == "refused_move":
                ex_cur = self.db.get_room_exit(prev_key, direction)
                already_recorded = bool(
                    ex_cur and (ex_cur.get("failure_category") or ex_cur.get("blocked_reason"))
                )
                if not already_recorded:
                    self.db.record_exit_failure(
                        prev_key,
                        direction,
                        lines or ["unknown_failure"],
                        fallback_outcome="unknown_failure",
                        now_utc=self._now_utc(),
                    )
            return False, prev_key

        if (
            prev_key
            and not has_exits_line
            and (stayed_same_vnum or synthetic_mode)
            and non_exit_text
            and non_exit_low not in ("ok", "ok.", "done")
        ):
            self.db.record_exit_failure(
                prev_key,
                direction,
                lines,
                fallback_outcome="unknown_failure",
                now_utc=self._now_utc(),
            )
            return False, prev_key

        area_hint = prev_room["area"] if prev_room else "Unknown Area"
        parsed = parse_look_block(lines, fallback_area=area_hint)
        if parsed.area_banner:
            avg_lvl, rec_min, rec_max = parsed.area_banner
            self.db.upsert_area(
                name=parsed.area_hint or area_hint,
                raw_line=f"(avg mob level {avg_lvl}, recommended {rec_min}-{rec_max})",
                level_range=f"{rec_min}-{rec_max}",
                avg_mob_level=avg_lvl,
                rec_min_level=rec_min,
                rec_max_level=rec_max,
            )

        # Resolve area without blindly inheriting previous room's area for unvisited rooms
        resolved_area = parsed.area_hint or area_hint
        matched_known_room = False

        if synthetic_mode:
            if expected_to_key:
                exp_room = self.db.get_room(expected_to_key)
                if (
                    exp_room
                    and exp_room["title"] == parsed.title
                    and (exp_room.get("exits_raw") or "") == (parsed.exits_raw or "")
                ):
                    resolved_area = exp_room["area"]
                    matched_known_room = True
            if not matched_known_room and parsed.area_banner is None:
                syn_row = self.db.conn.execute(
                    """
                    SELECT area FROM rooms
                    WHERE is_synthetic_vnum = 1 AND title = ? AND COALESCE(exits_raw, '') = ?
                    LIMIT 1
                    """,
                    (parsed.title, parsed.exits_raw or ""),
                ).fetchone()
                if syn_row:
                    resolved_area = str(syn_row["area"])
                    matched_known_room = True
            if not matched_known_room and parsed.area_banner is None:
                resolved_area = await self._resolve_area_via_where(resolved_area)
            eff_vnum = synthetic_room_vnum(resolved_area, parsed.title, parsed.exits_raw)
        else:
            if new_vnum is None:
                return False, prev_key
            eff_vnum = int(new_vnum)
            if expected_to_key:
                exp_room = self.db.get_room(expected_to_key)
                if exp_room and int(exp_room["vnum"]) == eff_vnum and exp_room["title"] == parsed.title:
                    resolved_area = exp_room["area"]
                    matched_known_room = True
            elif parsed.area_banner is None:
                for existing in self.db.get_rooms_by_vnum(eff_vnum):
                    if existing["title"] == parsed.title:
                        resolved_area = existing["area"]
                        matched_known_room = True
                        break
            if not matched_known_room and parsed.area_banner is None:
                resolved_area = await self._resolve_area_via_where(resolved_area)

        new_key = self.db.upsert_room(
            vnum=eff_vnum,
            title=parsed.title,
            area=resolved_area,
            description=parsed.description,
            exits_raw=parsed.exits_raw,
            items_seen=parsed.items_seen,
            mobs_seen=parsed.mobs_seen,
            raw_ansi_look="\n".join(lines),
            visited=True,
            is_synthetic_vnum=synthetic_mode,
        )

        desynced = False
        if expected_to_key is not None:
            if synthetic_mode:
                exp_room = self.db.get_room(expected_to_key)
                if exp_room is not None:
                    desynced = (
                        parsed.title != exp_room["title"]
                        or (parsed.exits_raw or "") != (exp_room.get("exits_raw") or "")
                        or new_key != expected_to_key
                    )
                else:
                    desynced = new_key != expected_to_key
            else:
                desynced = new_key != expected_to_key

        if desynced:
            logger.warning(
                "DESYNC DETECTED on '%s': expected %s, got %s. Re-looking and replanning.",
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
            room_vnum=eff_vnum,
            room_title=parsed.title,
            room_area=resolved_area,
            room_key=new_key,
        )

        if prev_key and prev_key != new_key:
            self.db.upsert_room_exit(
                from_room_key=prev_key,
                direction=direction,
                to_room_key=new_key,
                to_vnum=eff_vnum,
                verified=True,
                clear_failure=True,
            )

        for ex in parsed.exits:
            self.db.upsert_room_exit(
                from_room_key=new_key,
                direction=ex.direction,
                door_name=ex.door_name,
                is_closed=ex.is_closed,
                is_locked=ex.is_locked,
            )

        self._log_floor_items(parsed.items_seen, new_key)
        await self._scan_hidden_content(new_key, parsed.description)
        self._record_clerk_if_present(new_key, resolved_area, lines, parsed, vnum=eff_vnum)
        await self._mirror_mudlet_room(new_key, eff_vnum, parsed.title, resolved_area)

        dir_low = direction.strip().lower()
        back_dir = OPPOSITE_DIR.get(dir_low)
        self.db.set_kv(
            "last_room_entry",
            {
                "room_key": new_key,
                "from_room_key": prev_key,
                "entry_dir": dir_low,
                "back_dir": back_dir,
                "round_open": True,
                "ts": self._clock(),
            },
        )
        if self.db.is_yigos_room(new_key):
            if back_dir:
                self.db.set_kv("yigos_entry_back_dir", back_dir)
            char_lvl_now = self.db.get_character_state().get("level")
            if char_lvl_now is None or int(char_lvl_now) < self.ankheg_min_level:
                ankheg_rooms = self.db.get_kv("ankheg_east_forbidden_rooms", {}) or {}
                ankheg_rooms[new_key] = {"min_level": self.ankheg_min_level, "hazard": "Ankheg"}
                self.db.set_kv("ankheg_east_forbidden_rooms", ankheg_rooms)

        self.db.record_perf_metric(
            "travel",
            max(0.0, self._clock() - move_start),
            area=resolved_area,
            target=new_key,
            command=direction,
        )
        return True, new_key

    def _is_yigos_east_forbidden(self, room_key: str) -> bool:
        if not self.db.is_yigos_room(room_key):
            return False
        lvl = self.db.get_character_state().get("level")
        return lvl is None or int(lvl) < self.ankheg_min_level

    async def explore(self, max_steps: int = 200, inventory_items: Optional[list[str]] = None) -> int:
        if inventory_items is not None:
            inv = list(inventory_items)
        else:
            inv = [it["name"] for it in self.db.get_inventory_snapshot() if it.get("name")]
        self.last_stop_reason = None
        if not self.current_room_key:
            await self.sync_current_room(skip_if_known=True)

        steps_taken = 0
        while steps_taken < max_steps and not self.is_stopped():
            cur_key = self.current_room_key
            if not cur_key:
                break

            cur_room = self.db.get_room(cur_key)
            if self.area_readiness is not None:
                st_cur = self.db.get_character_state()
                mv_cur = st_cur.get("mv_cur")
                if mv_cur is not None and int(mv_cur) < 20:
                    self.last_stop_reason = "low_mv"
                    break
                cur_area = cur_room.get("area") if cur_room else st_cur.get("room_area")
                if cur_area:
                    rep_cur = self.area_readiness.evaluate_area_for_mapping(str(cur_area))
                    if rep_cur.recommended_action != "proceed":
                        self.last_stop_reason = rep_cur.recommended_action
                        break

            yigos_restricted = self._is_yigos_east_forbidden(cur_key)
            if yigos_restricted:
                ankheg_rooms = self.db.get_kv("ankheg_east_forbidden_rooms", {}) or {}
                if cur_key not in ankheg_rooms:
                    ankheg_rooms[cur_key] = {"min_level": self.ankheg_min_level, "hazard": "Ankheg"}
                    self.db.set_kv("ankheg_east_forbidden_rooms", ankheg_rooms)
                # From Yigos's room below threshold: NEVER explore further; take ONLY the exit used to enter.
                back_dir = self.db.get_kv("yigos_entry_back_dir")
                if not back_dir:
                    entry_ctx = self.db.get_kv("last_room_entry") or {}
                    if entry_ctx.get("room_key") == cur_key:
                        back_dir = entry_ctx.get("back_dir")
                if back_dir:
                    ex_back = self.db.get_room_exit(cur_key, back_dir)
                    if ex_back and (ex_back.get("is_closed") or ex_back.get("is_locked")):
                        await self._handle_door(cur_key, ex_back, inv)
                    if self.backtrack_stack and self.backtrack_stack[-1] == (ex_back.get("to_room_key") if ex_back else None):
                        self.backtrack_stack.pop()
                        self._save_stack()
                    ok_b, dest_b = await self.step_move(
                        back_dir,
                        expected_to_key=ex_back.get("to_room_key") if ex_back else None,
                    )
                    steps_taken += 1
                    if ok_b and dest_b != cur_key:
                        continue
                if self.backtrack_stack:
                    prev_target = self.backtrack_stack.pop()
                    self._save_stack()
                    path = find_shortest_path(
                        self.db,
                        cur_key,
                        prev_target,
                        avoid_dangerous=True,
                        ankheg_min_level=self.ankheg_min_level,
                        now_utc=self._now_utc(),
                    )
                    if path:
                        for d, dest in path:
                            if self.is_stopped():
                                break
                            await self.step_move(d, expected_to_key=dest)
                            steps_taken += 1
                        continue
                break

            if cur_room and (cur_room.get("dangerous") or cur_room.get("aggro_on_entry")) and not self._is_room_enterable(cur_key):
                if self.backtrack_stack:
                    prev_target = self.backtrack_stack.pop()
                    self._save_stack()
                    path = find_shortest_path(
                        self.db, cur_key, prev_target, avoid_dangerous=False, now_utc=self._now_utc()
                    )
                    if path:
                        for d, dest in path:
                            await self.step_move(d, expected_to_key=dest)
                        continue
                break

            now_utc = self._now_utc()
            unexplored = self.db.get_unexplored_exits_from(
                cur_key, now_utc=now_utc, include_reprobable=True
            )
            moved = False
            for ex in unexplored:
                if self.is_stopped():
                    break
                if ex.get("direction", "").lower() == "east" and self._is_yigos_east_forbidden(cur_key):
                    continue
                if ex.get("to_room_key"):
                    if not self._is_room_enterable(ex["to_room_key"]):
                        continue
                    if self.area_readiness is not None:
                        known_dest = self.db.get_room(ex["to_room_key"])
                        if known_dest and known_dest.get("area"):
                            if not self.area_readiness.evaluate_area_for_mapping(known_dest["area"]).ready:
                                continue
                if ex.get("is_closed") or ex.get("is_locked") or ex.get("failure_category") in ("closed_door", "locked_door"):
                    opened = await self._handle_door(cur_key, ex, inv)
                    if not opened:
                        continue
                ok, dest_key = await self.step_move(ex["direction"])
                steps_taken += 1
                if ok and dest_key and dest_key != cur_key:
                    dest_room = self.db.get_room(dest_key)
                    area_info = self.db.get_area(dest_room["area"]) if dest_room else None
                    safe_limit = self._safe_level_limit()
                    too_high = (
                        safe_limit is not None
                        and area_info is not None
                        and area_info.get("rec_min_level") is not None
                        and int(area_info["rec_min_level"]) > safe_limit
                    )
                    area_unready = False
                    if self.area_readiness is not None and dest_room and dest_room.get("area"):
                        dest_rep = self.area_readiness.evaluate_area_for_mapping(dest_room["area"])
                        if not dest_rep.ready:
                            area_unready = True
                    if dest_room and (
                        ((dest_room.get("dangerous") or dest_room.get("aggro_on_entry")) and not self._is_room_enterable(dest_key))
                        or too_high
                        or area_unready
                    ):
                        back_path = find_shortest_path(
                            self.db, dest_key, cur_key, avoid_dangerous=False, now_utc=self._now_utc()
                        )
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

            if self.backtrack_stack:
                target_key = self.backtrack_stack.pop()
                self._save_stack()
                path = find_shortest_path(
                    self.db,
                    cur_key,
                    target_key,
                    max_safe_level=self._safe_level_limit(),
                    avoid_dangerous=True,
                    room_safety_fn=self._is_room_enterable if self.bosses is not None else None,
                    ankheg_min_level=self.ankheg_min_level,
                    now_utc=self._now_utc(),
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

            best_path: Optional[list[tuple[str, str]]] = None
            if self.area_readiness is not None:
                frontier = self.area_readiness.pick_next_area_frontier(
                    from_room_key=cur_key,
                    room_safety_fn=self._is_room_enterable if self.bosses is not None else None,
                    max_safe_level=self._safe_level_limit(),
                )
                if frontier and frontier.get("path"):
                    best_path = frontier["path"]
            else:
                candidates = self.db.find_rooms_with_unexplored_exits(
                    now_utc=self._now_utc(), include_reprobable=True
                )
                for cand in candidates:
                    if cand == cur_key or self._is_yigos_east_forbidden(cand):
                        continue
                    p = find_shortest_path(
                        self.db,
                        cur_key,
                        cand,
                        max_safe_level=self._safe_level_limit(),
                        avoid_dangerous=True,
                        room_safety_fn=self._is_room_enterable if self.bosses is not None else None,
                        ankheg_min_level=self.ankheg_min_level,
                        now_utc=self._now_utc(),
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
        batches = self.map_builder.build_room_batches(room_key, include_center=True)
        await self.map_builder.send_map_batches(self.emit_mudlet, batches)

    async def sync_full_map_to_mudlet(self, *, batch_size: int = 10) -> int:
        if not self.mirror_to_mudlet or self.emit_mudlet is None:
            return 0
        st = self.db.get_character_state()
        batches = self.map_builder.build_batches(
            current_vnum=st.get("room_vnum"),
            batch_size=batch_size,
        )
        return await self.map_builder.send_map_batches(self.emit_mudlet, batches)
