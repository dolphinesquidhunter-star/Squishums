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
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Optional

from dod_bot_pkg.command_gate import CANON_DIR, CommandGate, FailedActionError
from dod_bot_pkg.db import (
    BotDatabase,
    classify_exit_failure,
    clean_mob_presence_name,
    normalize_mob_identity,
)
from dod_bot_pkg.mudlet_map import MudletMapBuilder
from dod_bot_pkg.parser import (
    AFFECT_APPLIED_RE,
    AFFECT_REMOVED_RE,
    AMBIENT_ROOM_RE,
    COMBAT_DOT_RE,
    COMBAT_HEAL_RE,
    COMBAT_REGEN_RE,
    COMMAND_FAILURE_LINE_RE,
    HUNGER_LINES,
    HUNGER_RE,
    LIGHT_OUT_RE,
    MOB_ARRIVAL_RE,
    MOB_BENIGN_PRESENCE_RE,
    MOB_DEAD_RE,
    MOB_DEPARTURE_RE,
    MOB_GREETING_RE,
    MOB_TELL_RE,
    PLAYER_DEATH_RE,
    SPELL_AFFECT_RE,
    THIRST_LINES,
    THIRST_RE,
    TRANSPORT_DOCK_RE,
    TRANSPORT_WAIT_RE,
    XP_RE,
    extract_special_triggers,
    is_non_mob_entity,
    looks_like_prompt,
    parse_fare_copper,
    strip_ansi,
)

logger = logging.getLogger("dod_mapper")

MIN_REBOARD_INTERVAL: float = 180.0
BARRIER_NOUNS: tuple[str, ...] = (
    "gate",
    "portcullis",
    "hatch",
    "grate",
    "barricade",
    "door",
)
_BARRIER_EXTRACT_RE = re.compile(
    r"\b(?:heavy|iron|oak|wooden|stone|steel|rusted|barred)?\s*(gate|portcullis|hatch|grate|barricade|door)\b",
    re.IGNORECASE,
)
_PORTAL_NOUN_RE = re.compile(
    r"\b(?:shimmering|glowing|swirling|magic(?:al)?|dark|ancient|stone|golden)?\s*(portal|archway|gateway|vortex|rift|mirror)\b",
    re.IGNORECASE,
)
_PORTAL_LVL_RE = re.compile(r"\blevel\s*(\d+)\b", re.IGNORECASE)
_TRANSPORT_TYPE_RE = re.compile(
    r"\b(airship|ferry|ship|boat|barge|vessel|skiff|galleon)\b",
    re.IGNORECASE,
)

HIDDEN_KEYWORDS = (
    "secret",
    "crack",
    "loose",
    "lever",
    "hidden",
    "recess",
    "wall",
)
SEARCH_GAP_SEC: float = 600.0
SEARCH_MAX_PASSES: int = 3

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


_INTERLEAVED_EMOTE_RE = re.compile(
    r"^(?:[A-Z][A-Za-z0-9'-]{1,24}(?:\s+[A-Z][A-Za-z0-9'-]{1,24})?|Someone|The\s+[A-Za-z-]+)\s+(?:"
    r"nods(?:\s+solemnly)?|smiles|grins|laughs|giggles|chuckles|sighs|shrugs|"
    r"bows|waves|winks|frowns|glances|stares(?:\s+at\s+you)?|looks\s+at\s+you|points\s+at\s+you|"
    r"shimmers\s+beneath.+|heals\s+you.+|says(?:,|\s+to\s+you,)|tells\s+you|"
    r"gives\s+you\s+.+|hands\s+you\s+.+|drops\s+.+|gets\s+.+|quaffs?\s+.+|recites?\s+.+"
    r")[.!]*$",
    re.IGNORECASE,
)

_INVENTORY_HEADER_OR_NOISE_RE = re.compile(
    r"^(?:"
    r"You are carrying(?:\s*\(\s*\d+\s*/\s*\d+\s*\))?:|"
    r"You are wearing:|"
    r"Your inventory:|"
    r"<(?:used as [^>]+|worn [^>]+|wielded[^>]*)>\s*|"
    r"\(\s*\d+\s*\)\s+.+|"
    r"Nothing\.(?:\s*)$|"
    r"\[(?:BOT|HP|\d+/\d+hp)|<BOTF\||"
    r"Welcome back to Dawn of Demise\.|Reconnecting\.|"
    r"\.\.\.Everything begins to fade to black\."
    r")",
    re.IGNORECASE,
)

_INVENTORY_START_RE = re.compile(
    r"^(?:You are carrying(?:\s*\(\s*\d+\s*/\s*\d+\s*\))?:|You are wearing:|Your inventory:)\s*$",
    re.IGNORECASE,
)

_INVENTORY_ITEM_CONTINUATION_RE = re.compile(
    r"^(?:"
    r"\s+.*|"
    r"Nothing\.|"
    r"\(\s*\d+\s*\)\s+.+|"
    r"<(?:used|worn|wielded)[^>]*>.*|"
    r"(?:\((?:Glowing|Humming|Magical|Invis|Hum|Glow)\)\s*)*"
    r"(?:a|an|the|some)\s+[a-z0-9' -]{2,55}"
    r")$",
    re.IGNORECASE,
)


_UTTERANCE_NOISE_RE = re.compile(
    r"^(?:You utter|.+?\s+utters?)\s+the\s+words?,?\s*['\"].+?['\"]\.?$",
    re.IGNORECASE,
)


_INTERLEAVED_HAZARD_RE = re.compile(
    r"^(?:"
    r"The corpse of .+ decays into dust\.?|"
    r"You shiver and suffer\.?|"
    r"You feel very sick\.?|"
    r"You catch a burning fever!?|"
    r"A warm feeling runs through your body\.?|"
    r"You feel better!\s*The poison leaves your veins\.?"
    r")$",
    re.IGNORECASE,
)


def _is_non_room_interleaved_line(line: str) -> bool:
    s = line.strip()
    if not s:
        return True
    if (
        looks_like_prompt(s)
        or _INVENTORY_HEADER_OR_NOISE_RE.match(s)
        or _INTERLEAVED_EMOTE_RE.match(s)
        or _INTERLEAVED_HAZARD_RE.match(s)
        or LIGHT_OUT_RE.search(s)
        or _UTTERANCE_NOISE_RE.match(s)
        or PLAYER_DEATH_RE.match(s)
        or MOB_ARRIVAL_RE.match(s)
        or MOB_DEPARTURE_RE.match(s)
        or AMBIENT_ROOM_RE.match(s)
        or MOB_GREETING_RE.match(s)
        or MOB_TELL_RE.match(s)
        or COMMAND_FAILURE_LINE_RE.match(s)
        or SPELL_AFFECT_RE.match(s)
        or COMBAT_HEAL_RE.match(s)
        or COMBAT_REGEN_RE.match(s)
        or COMBAT_DOT_RE.match(s)
        or AFFECT_APPLIED_RE.match(s)
        or AFFECT_REMOVED_RE.match(s)
        or HUNGER_RE.match(s)
        or THIRST_RE.match(s)
        or XP_RE.match(s)
        or MOB_DEAD_RE.match(s)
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
    in_inventory_block = False
    for line in plain_lines:
        st = line.strip()
        m_area = AREA_LEVEL_BANNER_RE.search(line)
        if m_area:
            in_inventory_block = False
            area_banner = (int(m_area.group(1)), int(m_area.group(2)), int(m_area.group(3)))
            continue
        if _INVENTORY_START_RE.match(st):
            in_inventory_block = True
            continue
        if in_inventory_block:
            if EXITS_LINE_RE.match(st) or looks_like_prompt(st):
                in_inventory_block = False
            elif _INVENTORY_ITEM_CONTINUATION_RE.match(line):
                continue
            else:
                in_inventory_block = False
        if _is_non_room_interleaved_line(line):
            continue
        filtered.append(line)

    while len(filtered) > 1 and EXITS_LINE_RE.match(filtered[0].strip()):
        filtered.pop(0)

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
        raw_desc_lines = [l.strip() for l in filtered[1:exits_idx]]
        tail_lines = [l.strip() for l in filtered[exits_idx + 1 :]]
    else:
        raw_desc_lines = [l.strip() for l in filtered[1:]]
        tail_lines = []

    desc_lines: list[str] = []
    items_seen: list[str] = []
    mobs_seen: list[str] = []
    unknown: list[str] = []

    _pre_exit_mob_re = re.compile(
        r"^.+?\s+(?:is standing here|is resting here|is sleeping here|floats here|"
        r"is hovering here|hovers here|is sneaking around here|is patrolling here|"
        r"stands proudly before you|stands here,?\s+ready to attack|is here forging weapons and armor)\.?$",
        re.IGNORECASE,
    )
    for dline in raw_desc_lines:
        if MOB_BENIGN_PRESENCE_RE.match(dline) or _pre_exit_mob_re.match(dline):
            clean_m = clean_mob_presence_name(dline) or dline
            if is_non_mob_entity(clean_m):
                items_seen.append(dline)
            else:
                mobs_seen.append(dline)
        else:
            desc_lines.append(dline)

    for t in tail_lines:
        low = t.lower()
        if AMBIENT_ROOM_RE.match(t) or looks_like_prompt(t):
            continue
        if any(w in low for w in ("lies here", "is here on the ground", "floating here", "glowing", "burns brightly", "message board")):
            items_seen.append(t)
        elif MOB_BENIGN_PRESENCE_RE.match(t) or any(
            w in low
            for w in (
                "is standing here",
                "is resting here",
                "is sleeping here",
                "floats here",
                "hovers here",
                "is hovering here",
                "stands proudly before you",
                "is here",
                "stands here",
                "sneaking around here",
                "patrolling here",
                "ready to attack",
                "forging weapons",
            )
        ):
            clean_m = clean_mob_presence_name(t) or t
            if is_non_mob_entity(clean_m):
                items_seen.append(t)
            else:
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
    escape: bool = False,
    allow_survival_transit: bool = False,
    allow_loose_reverse: bool = False,
    can_climb: Optional[bool] = None,
    is_flying: Optional[bool] = None,
    allow_cartobot: bool = False,
    include_unverified: bool = False,
    exclude_edges: Optional[set[tuple[str, str]]] = None,
    avoid_cartobot_danger: bool = True,
    repository_death_room_penalty: int = 0,
) -> Optional[list[tuple[str, str]]]:
    """Dijkstra shortest path over verified exits (default) or opt-in unified/Cartobot exits.

    Supports normal safe routing, `escape=True` (allows exiting dangerous/trap rooms),
    `allow_survival_transit=True` (SURVIVAL_TRIPS corridor override when healthy),
    `allow_loose_reverse=True` (reverse edge fallback when forward return edge is unmapped),
    `allow_cartobot=True` / `include_unverified=True` (opt-in unverified/Cartobot corridor fallback),
    and `exclude_edges` (temporary skip set of `(from_room_key, direction)` pairs for rerouting).
    """
    if start_room_key == goal_room_key:
        return []

    st_cur = db.get_character_state()
    eff_level = char_level if char_level is not None else st_cur.get("level")
    if now_utc is None:
        import time as _time
        eff_now = _time.time()
    else:
        eff_now = float(now_utc)

    hp_cur = st_cur.get("hp_cur")
    hp_max = st_cur.get("hp_max")
    healthy_for_transit = bool(
        hp_cur is None
        or not hp_max
        or int(hp_max) <= 0
        or (int(hp_cur) / int(hp_max)) >= 0.65
    )

    if allow_cartobot or include_unverified:
        adj_raw, room_meta = db.get_unified_adjacency(
            include_cartobot=bool(allow_cartobot),
            include_unverified=bool(include_unverified or allow_cartobot),
        )
    else:
        adj_raw, room_meta = db.get_verified_adjacency()
    below_ankheg = eff_level is None or int(eff_level) < int(ankheg_min_level)
    eval_ctx: Optional[dict[str, Any]] = None
    excluded_norm: set[tuple[str, str]] = {
        (str(fk), str(d).strip().lower()) for fk, d in (exclude_edges or ())
    }
    death_room_penalty = max(0, int(repository_death_room_penalty or 0))
    archive_death_vnums: set[int] = set()
    if death_room_penalty > 0:
        try:
            from dod_bot_pkg.knowledge_access import get_repository_room_telemetry

            meta_vnums: set[int] = set()
            for rk_m, m_dict in room_meta.items():
                rv = m_dict.get("vnum")
                if rv is not None:
                    meta_vnums.add(int(rv))
                else:
                    head = str(rk_m).split("::", 1)[0].strip()
                    if head.isdigit():
                        meta_vnums.add(int(head))
            if meta_vnums:
                telem = get_repository_room_telemetry(db, vnums=meta_vnums)
                archive_death_vnums = {
                    int(vn) for vn, td in telem.items() if td.get("archive_death_room")
                }
        except Exception:
            archive_death_vnums = set()

    # Optionally build synthetic reverse edges for unmapped return corridors (never across one_way/permanent)
    loose_adj: dict[str, list[dict[str, Any]]] = {}
    if allow_loose_reverse:
        existing_pairs: set[tuple[str, str]] = set()
        for fk, edges in adj_raw.items():
            for e in edges:
                existing_pairs.add((fk, str(e.get("direction") or "").lower()))
        for fk, edges in adj_raw.items():
            for e in edges:
                if e.get("is_permanent") or e.get("one_way"):
                    continue
                d_low = str(e.get("direction") or "").lower()
                rev_dir = OPPOSITE_DIR.get(d_low)
                tk = str(e.get("to_room_key") or "")
                if not rev_dir or not tk or (tk, rev_dir) in existing_pairs:
                    continue
                from_meta = room_meta.get(fk) or {}
                loose_adj.setdefault(tk, []).append(
                    {
                        "from_room_key": tk,
                        "direction": rev_dir,
                        "to_room_key": fk,
                        "is_closed": e.get("is_closed", 0),
                        "is_locked": e.get("is_locked", 0),
                        "blocked_reason": None,
                        "failure_category": None,
                        "is_permanent": 0,
                        "one_way": 0,
                        "to_area": from_meta.get("area"),
                        "to_dangerous": from_meta.get("dangerous", 0),
                        "to_aggro_on_entry": from_meta.get("aggro_on_entry", 0),
                        "to_is_trap_pocket": from_meta.get("is_trap_pocket", 0),
                        "to_cartobot_flags": from_meta.get("cartobot_flags", ""),
                        "to_room_quarantined_until_utc": from_meta.get("room_quarantined_until_utc"),
                        "to_area_quarantined_until_utc": from_meta.get("area_quarantined_until_utc"),
                        "to_rec_min_level": from_meta.get("rec_min_level"),
                        "to_avg_mob_level": from_meta.get("avg_mob_level"),
                        "_loose_reverse": True,
                    }
                )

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
        candidates = list(adj_raw.get(cur, ()))
        if allow_loose_reverse and cur in loose_adj:
            candidates.extend(loose_adj[cur])

        for edge in candidates:
            dir_low = str(edge.get("direction") or "").strip().lower()
            if (str(cur), dir_low) in excluded_norm:
                continue
            is_unverified_edge = bool(edge.get("requires_live_verification"))
            has_block = bool(
                edge.get("is_permanent")
                or edge.get("is_locked")
                or edge.get("blocked_reason")
                or edge.get("failure_category")
            )
            if not has_block:
                step_cost = 20 if edge.get("_loose_reverse") else (2 if edge.get("is_closed") else 1)
                if is_unverified_edge:
                    step_cost += 6
            else:
                if edge.get("is_permanent"):
                    continue
                cat = str(edge.get("failure_category") or "").strip().lower()
                if cat == "closed_door" or (
                    edge.get("is_closed")
                    and not edge.get("is_locked")
                    and edge.get("blocked_reason") in (None, "door_closed", "closed_door")
                ):
                    step_cost = 2 + (6 if is_unverified_edge else 0)
                else:
                    if not allow_conditional_reprobe:
                        continue
                    if eval_ctx is None:
                        eval_ctx = dict(db.get_exit_evaluation_context())
                        if eff_level is not None:
                            eval_ctx["level"] = int(eff_level)
                    rep = db.evaluate_exit_reprobe(edge, context=eval_ctx, now_utc=eff_now)
                    if not rep["should_reprobe"]:
                        continue
                    if rep.get("trigger") == "closed_door":
                        step_cost = 2
                    elif cat == "temporary_failure":
                        step_cost = 3
                    else:
                        step_cost = max(2, int(reprobe_cost))
                    if is_unverified_edge:
                        step_cost += 6

            nxt = edge["to_room_key"]
            needs_fly = bool(edge.get("requires_fly"))
            needs_climb = bool(edge.get("climb_skill"))
            if needs_fly or needs_climb:
                if eval_ctx is None:
                    eval_ctx = dict(db.get_exit_evaluation_context())
                    if eff_level is not None:
                        eval_ctx["level"] = int(eff_level)
                abilities = set(str(a).lower() for a in (eval_ctx.get("abilities") or []))
                eff_flying = (
                    bool(is_flying)
                    if is_flying is not None
                    else bool(abilities & {"fly", "flight", "levitate", "levitation"})
                )
                eff_climb = (
                    bool(can_climb)
                    if can_climb is not None
                    else bool(abilities & {"climb", "climbing"})
                )
                if needs_fly and not eff_flying:
                    continue
                if needs_climb and not (eff_climb or eff_flying):
                    continue
            rq_until = edge.get("to_room_quarantined_until_utc")
            aq_until = edge.get("to_area_quarantined_until_utc")
            is_quarantined = bool(
                (rq_until is not None and eff_now < float(rq_until))
                or (aq_until is not None and eff_now < float(aq_until))
            )
            is_trap = bool(edge.get("to_is_trap_pocket"))
            is_dang = bool(edge.get("to_dangerous") or edge.get("to_aggro_on_entry"))
            cb_flags = str(edge.get("to_cartobot_flags") or "").lower()
            to_area_low = str(edge.get("to_area") or "").lower()
            cb_danger = (
                avoid_cartobot_danger
                and "danger" in cb_flags
                and "town_caution_ignored" not in cb_flags
                and "town of blackmoor" not in to_area_low
                and to_area_low != "blackmoor"
            )

            if cur_is_yigos and below_ankheg and dir_low == "east":
                if room_safety_fn is None or not room_safety_fn(nxt):
                    continue

            if avoid_dangerous:
                if is_trap and not escape:
                    if room_safety_fn is None or not room_safety_fn(nxt):
                        continue
                if is_dang or is_quarantined or cb_danger:
                    if escape:
                        # Prefer safe rooms strongly during escape, but do not fail if crossing danger is only way out
                        step_cost += 120
                    elif room_safety_fn is None or not room_safety_fn(nxt):
                        continue

            rec_min = edge.get("to_rec_min_level")
            if max_safe_level is not None and rec_min is not None and rec_min > max_safe_level:
                if escape:
                    step_cost += 60
                elif allow_survival_transit and healthy_for_transit and not edge.get("to_aggro_on_entry") and not is_trap:
                    step_cost += 15
                else:
                    continue

            if death_room_penalty > 0 and archive_death_vnums:
                nxt_vnum_raw = (room_meta.get(nxt) or {}).get("vnum")
                if nxt_vnum_raw is None:
                    head = str(nxt).split("::", 1)[0].strip()
                    nxt_vnum = int(head) if head.isdigit() else None
                else:
                    nxt_vnum = int(nxt_vnum_raw)
                if nxt_vnum is not None and nxt_vnum in archive_death_vnums:
                    step_cost += death_room_penalty

            new_cost = cost + step_cost
            if new_cost < dist.get(nxt, 10**9):
                dist[nxt] = new_cost
                prev[nxt] = (cur, edge["direction"])
                heapq.heappush(heap, (new_cost, nxt))
    return None


def find_alternative_paths(
    db: BotDatabase,
    start_room_key: str,
    goal_room_key: str,
    *,
    k: int = 3,
    exclude_edges: Optional[set[tuple[str, str]]] = None,
    **kwargs: Any,
) -> list[list[tuple[str, str]]]:
    """Return up to `k` distinct shortest/alternative paths by progressively banning path edges."""
    if k <= 0:
        return []
    base_excl: set[tuple[str, str]] = {
        (str(fk), str(d).strip().lower()) for fk, d in (exclude_edges or ())
    }
    first = find_shortest_path(db, start_room_key, goal_room_key, exclude_edges=base_excl, **kwargs)
    if first is None:
        return []
    results: list[list[tuple[str, str]]] = [first]
    seen_sigs: set[tuple[tuple[str, str], ...]] = {tuple(first)}
    if not first or k == 1:
        return results

    frontier_paths: list[list[tuple[str, str]]] = [first]
    idx = 0
    while len(results) < int(k) and idx < len(frontier_paths):
        cur_path = frontier_paths[idx]
        idx += 1
        cur_node = start_room_key
        for d, nxt in cur_path:
            ban = (str(cur_node), str(d).strip().lower())
            alt = find_shortest_path(
                db,
                start_room_key,
                goal_room_key,
                exclude_edges=base_excl | {ban},
                **kwargs,
            )
            cur_node = nxt
            if alt is None:
                continue
            sig = tuple(alt)
            if sig not in seen_sigs:
                seen_sigs.add(sig)
                results.append(alt)
                frontier_paths.append(alt)
                if len(results) >= int(k):
                    break
    results.sort(key=lambda p: len(p))
    return results[: int(k)]


def plan_world_route(
    db: BotDatabase,
    start_room_key: str,
    goal_room_key: str,
    *,
    allow_cartobot: bool = True,
    avoid_dangerous: bool = True,
    char_level: Optional[int] = None,
    exclude_edges: Optional[set[tuple[str, str]]] = None,
) -> dict[str, Any]:
    """Plan a route preferring strictly verified exits first, then unified Cartobot bridges."""
    verified_path = find_shortest_path(
        db,
        start_room_key,
        goal_room_key,
        avoid_dangerous=avoid_dangerous,
        char_level=char_level,
        allow_cartobot=False,
        include_unverified=False,
        exclude_edges=exclude_edges,
    )
    if verified_path is not None:
        return {
            "found": True,
            "verified_only": True,
            "uses_cartobot": False,
            "steps": len(verified_path),
            "path": verified_path,
            "verification_needed_edges": [],
        }

    if not allow_cartobot:
        return {
            "found": False,
            "verified_only": False,
            "uses_cartobot": False,
            "steps": 0,
            "path": None,
            "verification_needed_edges": [],
        }

    unified_path = find_shortest_path(
        db,
        start_room_key,
        goal_room_key,
        avoid_dangerous=avoid_dangerous,
        char_level=char_level,
        allow_cartobot=True,
        include_unverified=True,
        exclude_edges=exclude_edges,
    )
    if unified_path is None:
        return {
            "found": False,
            "verified_only": False,
            "uses_cartobot": False,
            "steps": 0,
            "path": None,
            "verification_needed_edges": [],
        }

    adj_uni, _ = db.get_unified_adjacency(include_cartobot=True, include_unverified=True)
    needed: list[dict[str, Any]] = []
    cur = start_room_key
    for d, nxt in unified_path:
        d_low = str(d).strip().lower()
        edge = next(
            (e for e in adj_uni.get(cur, []) if str(e.get("direction") or "").lower() == d_low and e.get("to_room_key") == nxt),
            None,
        )
        if edge and edge.get("requires_live_verification"):
            needed.append(
                {
                    "from_room_key": cur,
                    "direction": d_low,
                    "to_room_key": nxt,
                    "edge_source": edge.get("edge_source"),
                }
            )
        cur = nxt

    return {
        "found": True,
        "verified_only": len(needed) == 0,
        "uses_cartobot": any(n.get("edge_source") == "cartobot_web" for n in needed),
        "steps": len(unified_path),
        "path": unified_path,
        "verification_needed_edges": needed,
    }


def analyze_world_connectivity(
    db: BotDatabase,
    *,
    start_room_key: Optional[str] = None,
    include_cartobot: bool = True,
) -> dict[str, Any]:
    """Analyze graph reachability, disconnected components, and unverified/incomplete exits."""
    adj_ver, meta_ver = db.get_verified_adjacency()
    adj_uni, meta_uni = (
        db.get_unified_adjacency(include_cartobot=True, include_unverified=True)
        if include_cartobot
        else (adj_ver, meta_ver)
    )
    anchor = start_room_key or db.get_character_state().get("room_key")
    if not anchor and meta_uni:
        anchor = next(iter(meta_uni.keys()))

    def _bfs(adj: dict[str, list[dict[str, Any]]], root: Optional[str]) -> set[str]:
        if not root:
            return set()
        seen = {root}
        q = deque([root])
        while q:
            u = q.popleft()
            for e in adj.get(u, []):
                if e.get("is_permanent"):
                    continue
                v = e.get("to_room_key")
                if v and v not in seen:
                    seen.add(v)
                    q.append(v)
        return seen

    reachable_verified = _bfs(adj_ver, anchor)
    reachable_unified = _bfs(adj_uni, anchor)

    unverified_bridges: list[dict[str, Any]] = []
    for fk, edges in adj_uni.items():
        for e in edges:
            if e.get("requires_live_verification"):
                unverified_bridges.append(
                    {
                        "from_room_key": fk,
                        "direction": e.get("direction"),
                        "to_room_key": e.get("to_room_key"),
                        "source": e.get("edge_source"),
                    }
                )

    incomplete_exits = [
        e for e in db.list_cartobot_exits() if int(e.get("is_incomplete") or 0) == 1
    ]
    return {
        "anchor_room_key": anchor,
        "local_room_count": len(meta_ver),
        "unified_room_count": len(meta_uni),
        "reachable_verified_count": len(reachable_verified),
        "reachable_unified_count": len(reachable_unified),
        "cartobot_unlocked_additional_rooms": max(0, len(reachable_unified) - len(reachable_verified)),
        "unverified_bridge_count": len(unverified_bridges),
        "incomplete_cartobot_exit_count": len(incomplete_exits),
    }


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
        world_intel: Optional[Any] = None,
        knowledge: Optional[Any] = None,
    ) -> None:
        self.db = db
        self.gate = gate
        _user_stopped = is_stopped or (lambda: False)
        self.is_stopped = lambda: bool(
            _user_stopped() or (hasattr(self.gate, "is_stopped") and self.gate.is_stopped())
        )
        self.emit_mudlet = emit_mudlet
        self.mirror_to_mudlet = mirror_to_mudlet
        self.bosses = bosses
        self.ankheg_min_level = int(ankheg_min_level)
        self.catalogue = catalogue
        self.area_readiness = area_readiness
        self.world_intel = world_intel
        self.knowledge = knowledge
        import time as _time
        self._clock = clock or _time.monotonic
        self._wall_clock = wall_clock
        self.map_builder = MudletMapBuilder(self.db)
        self.backtrack_stack: list[str] = self.db.get_kv("mapper_backtrack_stack", [])
        self.current_room_key: Optional[str] = self.db.get_character_state().get("room_key")
        self.last_stop_reason: Optional[str] = None
        # (room_key, room_vnum) -> (monotonic_ts, resolved_area_or_none)
        self._where_area_cache: dict[tuple[str, Any], tuple[float, Optional[str]]] = {}
        self._where_cache_ttl_sec: float = 60.0
        self._where_miss_cooldown_sec: float = 45.0

    def get_area_travel_hints(self, target_area: str) -> list[dict[str, Any]]:
        if self.world_intel is None:
            return []
        return list(self.world_intel.find_travel_methods(target_area))

    def get_unexplored_map_targets(self, area_name: str) -> dict[str, Any]:
        """Return confirmed live exits strictly separate from unverified inferred ASCII map edges."""
        if self.world_intel is None:
            return {
                "area_name": area_name,
                "map_count": 0,
                "associated_room_vnums": [],
                "confirmed_live_exits": [],
                "inferred_map_connections": [],
            }
        hints = dict(self.world_intel.get_map_navigation_hints(area_name))
        for edge in hints.get("inferred_map_connections", []):
            edge["requires_live_probe"] = True
        return hints

    def reconcile_ascii_maps(self) -> dict[str, int]:
        if self.world_intel is None:
            return {"maps_updated": 0, "rooms_linked": 0, "exits_confirmed": 0}
        return dict(self.world_intel.reconcile_maps_with_live_rooms())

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
            # Extract item name from common ground descriptions, skipping room fixtures/corpses
            name = re.sub(
                r"\s+(?:lies here|stands here|rests against [^.]*|is here on the ground|is floating here|glows here|burns brightly|is here).*$",
                "",
                clean,
                flags=re.IGNORECASE,
            ).strip(" .")
            if not name or is_non_mob_entity(name):
                continue
            if re.match(r"^(?:the\s+)?corpse of\b", name, re.IGNORECASE):
                continue
            self.catalogue.log_item_encounter(
                name,
                source="floor",
                origin_room_key=room_key,
                enqueue_identify=True,
            )

    def _is_room_enterable(self, room_key: str) -> bool:
        if self.db.is_room_quarantined(room_key, now_utc=self._now_utc()):
            return False
        if self.bosses is not None and hasattr(self.bosses, "is_room_safe_to_enter"):
            ok, _ = self.bosses.is_room_safe_to_enter(room_key)
            return ok
        room = self.db.get_room(room_key)
        if not room:
            return True
        if room.get("dangerous") or room.get("aggro_on_entry") or room.get("is_trap_pocket"):
            return False
        return True

    def check_provision_below(self, room_key: str, direction: str) -> tuple[bool, str]:
        """Pre-drop safety check before descending or crossing a one-way exit."""
        dir_low = direction.strip().lower()
        ex = self.db.get_room_exit(room_key, dir_low)
        is_one_way = bool(ex and ex.get("one_way"))
        if not is_one_way and dir_low != "down":
            return True, "not_one_way_drop"
        verified_return_up = False
        if not is_one_way and dir_low == "down" and ex and ex.get("to_room_key"):
            rev_ex = self.db.get_room_exit(ex["to_room_key"], "up")
            verified_return_up = bool(
                rev_ex and rev_ex.get("verified") and not rev_ex.get("is_permanent")
            )
            if verified_return_up:
                return True, "verified_return_up"
        # A downward exit without a verified reciprocal up edge is a
        # potential one-way drop even before the mapper has classified it.
        requires_escape = is_one_way or dir_low == "down"

        st = self.db.get_character_state()
        cls = st.get("class_name")
        lvl = int(st.get("level") or 1)
        has_wor_skill = bool(
            cls and self.db.character_has_usable_skill(cls, "word of recall", lvl, char_name=st.get("char_name"))
        )
        # A learned spell with unknown/empty current resource is not a verified
        # escape capability. Do not assume it can be cast after the drop.
        res_cur = st.get("resource_cur")
        res_max = st.get("resource_max")
        has_wor = bool(
            has_wor_skill
            and res_cur is not None
            and res_max is not None
            and int(res_cur) > 0
            and int(res_max) > 0
        )
        recall_scroll_count = sum(
            int(r.get("count") or 0)
            for r in self.db.get_consumables(identified_only=True)
            if str(r.get("role") or "").lower() == "recall"
            and str(r.get("item_type") or "").lower() == "scroll"
        )
        # Cartobot requires two return scrolls, or one plus verified favor.
        # Favor is not currently represented in character_state, so fail
        # closed on a single scroll rather than assuming prayer will work.
        has_recall_book = recall_scroll_count >= 2
        cur_room = self.db.get_room(room_key)
        cur_area = cur_room.get("area") if cur_room else st.get("room_area")
        area_row = self.db.get_area(str(cur_area)) if cur_area else None
        area_norecall = bool(area_row and str(area_row.get("recall_policy") or "").lower() == "restricted")

        if requires_escape and area_norecall:
            return False, "one_way_in_norecall_area"
        if requires_escape and not (has_wor or has_recall_book):
            return False, "one_way_without_verified_escape"

        hp_cur = st.get("hp_cur")
        hp_max = st.get("hp_max")
        if requires_escape:
            if hp_cur is None or hp_max is None or int(hp_max) <= 0:
                return False, "unknown_hp_before_one_way_drop"
            if int(hp_cur) < 0 or int(hp_cur) / int(hp_max) < 0.70:
                return False, "low_hp_before_one_way_drop"
        return True, "provisioned"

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
        self,
        cmd: str,
        cooldown_key: Optional[str] = None,
        *,
        respect_cooldown: bool = True,
    ) -> tuple[bool, str, list[str], Optional[int]]:
        if self.is_stopped():
            return False, "stopped", [], self.db.get_character_state().get("room_vnum")
        try:
            res = await self.gate.send(
                cmd,
                cooldown_key=cooldown_key,
                respect_cooldown=respect_cooldown,
            )
        except FailedActionError as exc:
            vnum = self.db.get_character_state().get("room_vnum")
            return False, str(exc), [], vnum
        vnum = self.db.get_character_state().get("room_vnum")
        return res.outcome == "ok", res.outcome, res.lines, vnum

    async def _resolve_area_via_where(self, fallback_area: str) -> str:
        """Query `where` via CommandGate only when verified and no fresh cached area exists for this room."""
        if not self.db.is_command_verified("where"):
            return fallback_area
        st = self.db.get_character_state()
        cache_key = (str(st.get("room_key") or self.current_room_key or ""), st.get("room_vnum"))
        now = float(self._clock())
        cached = self._where_area_cache.get(cache_key)
        if cached is not None:
            c_ts, c_area = cached
            ttl = self._where_cache_ttl_sec if c_area else self._where_miss_cooldown_sec
            if (now - c_ts) < ttl:
                return c_area or fallback_area
        ok_w, _, w_lines, _ = await self._run_via_gate(
            "where", cooldown_key="mapper:where"
        )
        if not ok_w or not w_lines:
            self._where_area_cache[cache_key] = (float(self._clock()), None)
            return fallback_area
        found = parse_where_area(w_lines, self.db)
        self._where_area_cache[cache_key] = (float(self._clock()), found)
        return found or fallback_area

    @staticmethod
    def _is_usable_look_parse(parsed: ParsedRoomLook, joined_look_low: str) -> bool:
        title = str(parsed.title or "").strip()
        if not title or title == "Unknown Room" or _is_non_room_interleaved_line(title):
            return False
        is_obscured = (
            "pitch black" in joined_look_low
            or "too dark" in joined_look_low
            or "can't see a thing" in joined_look_low
        )
        if not parsed.exits_raw and not (parsed.description or "").strip() and not is_obscured:
            return False
        return True

    def _is_corrupted_phantom_room(self, room_row: Optional[dict[str, Any]]) -> bool:
        if not room_row:
            return False
        title = str(room_row.get("title") or "").strip()
        if not title or title == "Unknown Room":
            return True
        if _is_non_room_interleaved_line(title):
            return True
        return False

    def sanitize_phantom_rooms(self) -> dict[str, int]:
        """Remove or reconcile corrupted phantom rooms (e.g. inventory/emote titles) cleanly."""
        rows = [
            dict(r)
            for r in self.db.conn.execute("SELECT * FROM rooms ORDER BY vnum ASC").fetchall()
        ]
        by_vnum: dict[int, list[dict[str, Any]]] = {}
        for r in rows:
            if r.get("vnum") is not None:
                by_vnum.setdefault(int(r["vnum"]), []).append(r)

        removed = 0
        reassigned_exits = 0
        for r in rows:
            if not self._is_corrupted_phantom_room(r):
                continue
            rk = str(r.get("room_key") or "")
            vnum = r.get("vnum")
            replacement: Optional[dict[str, Any]] = None
            if vnum is not None:
                cands = [
                    c for c in by_vnum.get(int(vnum), [])
                    if c.get("room_key") != rk and not self._is_corrupted_phantom_room(c)
                ]
                cands.sort(
                    key=lambda c: (
                        1 if c.get("visited") else 0,
                        1 if str(c.get("exits_raw") or "").strip() else 0,
                        1 if str(c.get("area") or "") != "Unknown Area" else 0,
                    ),
                    reverse=True,
                )
                if cands:
                    replacement = cands[0]

            if replacement is not None:
                rep_key = str(replacement["room_key"])
                for col in ("from_room_key", "to_room_key"):
                    try:
                        cur = self.db.conn.execute(
                            f"UPDATE OR IGNORE room_exits SET {col} = ? WHERE {col} = ?",
                            (rep_key, rk),
                        )
                        reassigned_exits += max(0, int(cur.rowcount or 0))
                    except Exception:
                        pass
            for tbl, col in (
                ("room_exits", "from_room_key"),
                ("room_exits", "to_room_key"),
                ("floor_items", "room_key"),
                ("quest_givers", "room_key"),
                ("regeneration_rooms", "room_key"),
            ):
                try:
                    self.db.conn.execute(f"DELETE FROM {tbl} WHERE {col} = ?", (rk,))
                except Exception:
                    pass
            self.db.conn.execute("DELETE FROM rooms WHERE room_key = ?", (rk,))
            if self.current_room_key == rk:
                self.current_room_key = str(replacement["room_key"]) if replacement else None
            removed += 1

        if removed > 0:
            self.db.conn.commit()
            self.db.invalidate_edges_cache()
        return {"phantom_rooms_removed": removed, "exits_reassigned": reassigned_exits}

    async def sync_current_room(
        self, current_area: str = "Unknown Area", *, skip_if_known: bool = False
    ) -> Optional[str]:
        if skip_if_known:
            st = self.db.get_character_state()
            p_vnum = st.get("room_vnum")
            p_key = st.get("room_key")
            if p_vnum is not None and p_key:
                existing = self.db.get_room(p_key)
                if (
                    existing
                    and existing.get("visited")
                    and int(existing["vnum"]) == int(p_vnum)
                    and not self._is_corrupted_phantom_room(existing)
                ):
                    self.current_room_key = p_key
                    return p_key
            if p_vnum is not None:
                matches = [
                    r
                    for r in self.db.get_rooms_by_vnum(int(p_vnum))
                    if r.get("visited") and not self._is_corrupted_phantom_room(r)
                ]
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
        if not self._is_usable_look_parse(parsed, joined_look_low):
            # Retry look once in case an unsolicited ambient/NPC cast + prompt split the first look capture
            if not self.is_stopped():
                try:
                    res2 = await self.gate.send("look", cooldown_key="mapper:look_retry", respect_cooldown=False)
                    if res2.outcome == "ok" and res2.lines:
                        joined2 = "\n".join(strip_ansi(l).strip().lower() for l in res2.lines)
                        parsed2 = parse_look_block(res2.lines, fallback_area=current_area)
                        if self._is_usable_look_parse(parsed2, joined2):
                            lines = res2.lines
                            joined_look_low = joined2
                            parsed = parsed2
                            vnum = self.db.get_character_state().get("room_vnum")
                except FailedActionError:
                    pass

        if not self._is_usable_look_parse(parsed, joined_look_low):
            logger.warning(
                "Skipping room upsert from unusable look output (title=%r, exits=%r)",
                parsed.title,
                parsed.exits_raw,
            )
            if vnum is not None:
                valid_existing = [
                    r
                    for r in self.db.get_rooms_by_vnum(int(vnum))
                    if not self._is_corrupted_phantom_room(r)
                ]
                valid_existing.sort(
                    key=lambda r: (
                        1 if str(r.get("exits_raw") or "").strip() else 0,
                        1 if str(r.get("area") or "") != "Unknown Area" else 0,
                        1 if r.get("visited") else 0,
                    ),
                    reverse=True,
                )
                if valid_existing:
                    best = valid_existing[0]
                    self.current_room_key = best["room_key"]
                    self.db.update_character_vitals(
                        room_vnum=int(vnum),
                        room_title=best["title"],
                        room_area=best["area"],
                        room_key=best["room_key"],
                    )
                    return best["room_key"]
            return self.current_room_key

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

        halluc_until = self.db.get_kv("hallucinating_until_utc")
        is_hallucinating = bool(halluc_until is not None and self._now_utc() < float(halluc_until))

        for unk in parsed.unknown_lines:
            self.db.log_unknown_line(unk, unk, "mapper_look", room_vnum=eff_vnum)

        room_is_obscured = (
            parsed.title == "Unknown Room"
            or "pitch black" in (parsed.description or "").lower()
            or "too dark" in (parsed.description or "").lower()
        )
        if is_hallucinating and cur_room_row is not None and cur_room_row.get("visited"):
            # Freeze existing room title/description/exits during hallucination; only refresh mobs if title matches
            preserved_key = str(cur_room_row["room_key"])
            if parsed.title == cur_room_row.get("title"):
                self.db.upsert_room(
                    vnum=int(cur_room_row["vnum"]),
                    title=str(cur_room_row["title"]),
                    area=str(cur_room_row["area"]),
                    description=cur_room_row.get("description") or parsed.description,
                    exits_raw=cur_room_row.get("exits_raw") or parsed.exits_raw,
                    sector=cur_room_row.get("sector") or parsed.sector,
                    items_seen=parsed.items_seen,
                    mobs_seen=parsed.mobs_seen,
                    visited=True,
                    is_synthetic_vnum=bool(cur_room_row.get("is_synthetic_vnum")),
                    replace_mobs_seen=not room_is_obscured,
                )
            self.current_room_key = preserved_key
            return preserved_key

        # Guard against bounced / transient title pollution overwriting an established visited room on the same vnum
        if not is_synthetic:
            existing_valid = [
                r for r in self.db.get_rooms_by_vnum(eff_vnum)
                if r.get("visited") and not self._is_corrupted_phantom_room(r)
            ]
            if existing_valid and all(str(r.get("title") or "") != parsed.title for r in existing_valid):
                if not parsed.exits_raw:
                    best = existing_valid[0]
                    logger.warning(
                        "Preserving visited vnum #%d title %r against exitless title mismatch %r",
                        eff_vnum, best.get("title"), parsed.title,
                    )
                    self.current_room_key = str(best["room_key"])
                    return str(best["room_key"])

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
            replace_mobs_seen=not room_is_obscured,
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
        # Purge any previously captured corrupted phantom room on this vnum (0 exits, 0 desc, interleaved/ambient title)
        if not is_synthetic:
            for cand_row in self.db.get_rooms_by_vnum(eff_vnum):
                cand_key = cand_row.get("room_key")
                if (
                    cand_key
                    and cand_key != room_key
                    and not str(cand_row.get("description") or "").strip()
                    and self._is_corrupted_phantom_room(cand_row)
                ):
                    for tbl, col in (
                        ("room_exits", "from_room_key"),
                        ("room_exits", "to_room_key"),
                        ("floor_items", "room_key"),
                        ("quest_givers", "room_key"),
                        ("regeneration_rooms", "room_key"),
                    ):
                        try:
                            self.db.conn.execute(f"DELETE FROM {tbl} WHERE {col} = ?", (cand_key,))
                        except Exception:
                            pass
                    try:
                        self.db.conn.execute("DELETE FROM rooms WHERE room_key = ?", (cand_key,))
                        self.db.conn.commit()
                        self.db.invalidate_edges_cache()
                    except Exception:
                        pass

        for ex in parsed.exits:
            self.db.upsert_room_exit(
                from_room_key=room_key,
                direction=ex.direction,
                door_name=ex.door_name,
                is_closed=ex.is_closed,
                is_locked=ex.is_locked,
            )

        self._log_floor_items(parsed.items_seen, room_key)
        self._record_room_mob_observations(
            room_key,
            eff_vnum,
            area,
            parsed.mobs_seen,
            reconcile_absences=not room_is_obscured,
            source="room_look",
        )
        await self._scan_hidden_content(room_key, parsed.description)
        self.discover_room_mechanics(
            room_key,
            parsed.description,
            parsed.items_seen,
            parsed.mobs_seen,
            lines,
            area=area,
        )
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
        now_utc = self._now_utc()
        scanned_rooms = dict(self.db.get_kv("mapper_hidden_scanned_rooms", {}) or {})
        prev_entry = scanned_rooms.get(room_key)
        if isinstance(prev_entry, dict):
            prev_sig = prev_entry.get("sig")
            prev_ts = float(prev_entry.get("ts") or 0.0)
            if prev_sig == desc_sig and (now_utc - prev_ts) < SEARCH_GAP_SEC:
                return
        elif isinstance(prev_entry, str) and prev_entry == desc_sig:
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
        char_lvl = int(state.get("level") or 1)
        char_name = state.get("char_name")

        skill_cmds: list[str] = []
        for sk in ("detect hidden", "detect traps", "search"):
            if self.db.character_has_usable_skill(
                char_class, sk, char_lvl, char_name=char_name
            ):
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
            max_passes = SEARCH_MAX_PASSES if (cmd_low == "search" and matched_keywords) else 1
            for pass_idx in range(max_passes):
                if self.is_stopped():
                    break
                cd_key = (
                    f"mapper:hidden:{room_key}:{cmd}"
                    if pass_idx == 0
                    else f"mapper:hidden:{room_key}:{cmd}:p{pass_idx}"
                )
                ok, outcome_str, lines, _ = await self._run_via_gate(
                    cmd, cooldown_key=cd_key, respect_cooldown=(pass_idx == 0)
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
                    break
                if not joined:
                    break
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
                        break
                    if cmd_low == "search" and ("nothing unusual" in joined_low or "you find nothing" in joined_low):
                        continue
                    break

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
                if discovered_dir is not None or joined:
                    break

        scanned_rooms[room_key] = {"sig": desc_sig, "ts": now_utc}
        self.db.set_kv("mapper_hidden_scanned_rooms", scanned_rooms)

    def _candidate_barrier_nouns(
        self,
        room_key: str,
        direction: str,
        exit_row: dict[str, Any],
        extra_text: str = "",
    ) -> list[str]:
        candidates: list[str] = []
        door_nm = str(exit_row.get("door_name") or "").strip().lower()
        if door_nm:
            candidates.append(door_nm)
        rm = self.db.get_room(room_key)
        desc_pool = f"{extra_text} {(rm or {}).get('description') or ''}"
        for m in _BARRIER_EXTRACT_RE.finditer(desc_pool):
            noun = m.group(1).strip().lower()
            if noun and noun not in candidates:
                candidates.append(noun)
        for noun in ("gate", "portcullis", "hatch", "grate", "door"):
            if noun not in candidates and noun in desc_pool.lower():
                candidates.append(noun)
        return candidates

    async def _handle_door(
        self,
        room_key: str,
        exit_row: dict[str, Any],
        inventory_items: list[str],
        *,
        max_unlock_tries: int = 3,
        preferred_key: Optional[str] = None,
    ) -> bool:
        direction = str(exit_row["direction"])
        if not exit_row.get("is_closed") and not exit_row.get("is_locked"):
            return True

        preferred_noun = str(exit_row.get("door_name") or "").strip().lower() or None
        target_cmd_token = direction

        ok_open, _, open_lines, _ = await self._run_via_gate(
            f"open {target_cmd_token}", cooldown_key=f"mapper:open:{room_key}:{target_cmd_token}"
        )
        if not ok_open:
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

        # Fallback: try named barrier nouns (gate, portcullis, hatch, grate, door) if direction had no door
        if any(
            miss in open_text
            for miss in ("you see no", "no door", "i see no", "don't see", "do not see", "can't open")
        ) or ("locked" not in open_text and "open" not in open_text and open_text):
            for cand_noun in self._candidate_barrier_nouns(room_key, direction, exit_row, open_text):
                if cand_noun == target_cmd_token or self.is_stopped():
                    continue
                ok_n, _, lines_n, _ = await self._run_via_gate(
                    f"open {cand_noun}",
                    cooldown_key=f"mapper:open_noun:{room_key}:{cand_noun}",
                )
                txt_n = " ".join(strip_ansi(l) for l in (lines_n or [])).lower()
                if ok_n and (
                    "locked" in txt_n
                    or "you open" in txt_n
                    or "already open" in txt_n
                    or f"the {cand_noun}" in txt_n
                ):
                    target_cmd_token = cand_noun
                    preferred_noun = cand_noun
                    open_lines = lines_n
                    open_text = txt_n
                    self.db.upsert_room_exit(
                        from_room_key=room_key,
                        direction=direction,
                        door_name=cand_noun,
                        is_closed=bool(exit_row.get("is_closed")),
                        is_locked=bool(exit_row.get("is_locked") or ("locked" in txt_n)),
                    )
                    break

        if "locked" in open_text or exit_row.get("is_locked"):
            attempts_map = self.db.get_kv("door_unlock_attempts", {}) or {}
            door_id = f"{room_key}::{direction.lower()}"
            tries_so_far = int(attempts_map.get(door_id, 0))
            unlocked = False
            key_label = preferred_key or ("inventory_key" if inventory_items else "auto")

            unlock_targets = [target_cmd_token]
            if direction.lower() not in unlock_targets:
                unlock_targets.append(direction.lower())
            for cand_n in self._candidate_barrier_nouns(room_key, direction, exit_row, open_text):
                if cand_n not in unlock_targets:
                    unlock_targets.append(cand_n)

            while tries_so_far < max_unlock_tries and not self.is_stopped():
                tries_so_far += 1
                attempts_map[door_id] = tries_so_far
                self.db.set_kv("door_unlock_attempts", attempts_map)
                used_token = unlock_targets[0]
                unlock_lines: list[str] = []
                ok_u = False
                for utok in unlock_targets:
                    if self.is_stopped():
                        break
                    ok_u, _, unlock_lines, _ = await self._run_via_gate(
                        f"unlock {utok}",
                        cooldown_key=f"mapper:unlock:{room_key}:{utok}:{tries_so_far}",
                    )
                    utxt = " ".join(strip_ansi(l) for l in (unlock_lines or [])).lower()
                    if any(miss in utxt for miss in ("you see no", "don't see", "do not see")):
                        continue
                    used_token = utok
                    break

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
                    target_cmd_token = used_token
                    unlocked = True
                    break

            if unlocked:
                ok_o2, _, open_lines2, _ = await self._run_via_gate(
                    f"open {target_cmd_token}",
                    cooldown_key=f"mapper:open2:{room_key}:{target_cmd_token}",
                )
                open_text2 = " ".join(strip_ansi(l) for l in open_lines2).lower()
                _open_fail_tokens = (
                    "locked",
                    "cannot",
                    "can't",
                    "you see no",
                    "don't see",
                    "do not see",
                    "isn't closed",
                    "nothing happens",
                    "huh?",
                )
                if ok_o2 and open_text2.strip() and not any(tok in open_text2 for tok in _open_fail_tokens) and (
                    "you open" in open_text2
                    or "already open" in open_text2
                    or "unlocked" in open_text2
                    or "creaks open" in open_text2
                    or "swings open" in open_text2
                    or open_text2.strip() in ("ok.", "ok")
                ):
                    self.db.upsert_room_exit(
                        from_room_key=room_key,
                        direction=direction,
                        door_name=preferred_noun,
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

        _open_fail_tokens_main = (
            "locked",
            "cannot",
            "can't",
            "you see no",
            "don't see",
            "do not see",
            "nothing happens",
            "huh?",
        )
        if (
            ok_open
            and open_text.strip()
            and not any(tok in open_text for tok in _open_fail_tokens_main)
            and (
                "you open the door" in open_text
                or "you open" in open_text
                or "already open" in open_text
                or "creaks open" in open_text
                or "swings open" in open_text
            )
        ):
            self.db.upsert_room_exit(
                from_room_key=room_key,
                direction=direction,
                door_name=preferred_noun,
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

    _NON_STANDING_POSITIONS = frozenset({"resting", "sleeping", "sitting"})
    _POSITION_MOVE_REFUSALS = (
        "nah... you feel too relaxed",
        "you must be standing",
        "better stand up",
        "in your dreams",
    )

    async def _ensure_standing_before_move(
        self, *, sleeping_hint: bool = False
    ) -> bool:
        """Stand (and wake first if sleeping) via CommandGate before attempting movement."""
        if self.is_stopped():
            return False
        woke = False
        if sleeping_hint:
            try:
                wake_res = await self.gate.send("wake", cooldown_key="mapper:wake")
            except FailedActionError:
                return False
            if self.is_stopped():
                return False
            wake_joined = " ".join(
                strip_ansi(l).strip().lower() for l in (wake_res.lines or [])
            )
            if "stand up" in wake_joined and wake_res.outcome == "ok":
                self.db.update_character_vitals(position="standing")
                return True
            if wake_res.outcome != "ok" and "already awake" not in wake_joined and "aren't sleeping" not in wake_joined:
                return False
            woke = True

        for attempt in range(2):
            if self.is_stopped():
                return False
            try:
                stand_res = await self.gate.send("stand", cooldown_key="mapper:stand")
            except FailedActionError:
                return False
            if self.is_stopped():
                return False
            stand_joined = " ".join(
                strip_ansi(l).strip().lower() for l in (stand_res.lines or [])
            )
            if "in your dreams" in stand_joined and not woke and attempt == 0:
                try:
                    wake_res = await self.gate.send("wake", cooldown_key="mapper:wake")
                except FailedActionError:
                    return False
                if self.is_stopped():
                    return False
                wake_joined = " ".join(
                    strip_ansi(l).strip().lower() for l in (wake_res.lines or [])
                )
                woke = True
                if "stand up" in wake_joined and wake_res.outcome == "ok":
                    self.db.update_character_vitals(position="standing")
                    return True
                continue
            if stand_res.outcome != "ok":
                return False
            if any(
                blk in stand_joined
                for blk in ("too stunned", "paralyzed", "hurt far too bad", "you can't", "cannot")
            ):
                return False
            self.db.update_character_vitals(position="standing")
            return True
        return False

    async def step_move(
        self,
        direction: str,
        expected_to_key: Optional[str] = None,
        *,
        allow_one_way_escape: bool = False,
    ) -> tuple[bool, Optional[str]]:
        """Execute one directional move strictly through CommandGate."""
        move_start = self._clock()
        if self.is_stopped():
            return False, None
        prev_key = self.current_room_key
        prev_room = self.db.get_room(prev_key) if prev_key else None
        prev_vnum = prev_room["vnum"] if prev_room else None

        if prev_key and not allow_one_way_escape:
            canon_dir = CANON_DIR.get(direction.strip().lower(), direction.strip().lower())
            provision_ok, provision_reason = self.check_provision_below(prev_key, canon_dir)
            if not provision_ok:
                self.last_stop_reason = f"pre_move_provision:{provision_reason}"
                return False, prev_key

        # Stand up proactively if character is known to be resting/sleeping/sitting
        st_pre = self.db.get_character_state()
        pre_pos = str(st_pre.get("position") or "").strip().lower()
        if pre_pos in self._NON_STANDING_POSITIONS:
            stood = await self._ensure_standing_before_move(
                sleeping_hint=(pre_pos == "sleeping"),
            )
            if not stood:
                return False, (None if self.is_stopped() else prev_key)

        move_cd_key = f"mapper:move:{prev_key}:{direction}"
        ok, outcome, lines, new_vnum = await self._run_via_gate(
            direction, cooldown_key=move_cd_key
        )
        if self.is_stopped():
            return False, None

        # Reactive recovery if move was refused solely because character was not standing
        if (not ok or outcome in ("refused_move", "failed")) and lines:
            joined_fail_low = " ".join(strip_ansi(l).strip().lower() for l in lines)
            if any(pat in joined_fail_low for pat in self._POSITION_MOVE_REFUSALS):
                sleeping_hint = "in your dreams" in joined_fail_low
                self.db.update_character_vitals(
                    position="sleeping" if sleeping_hint else "resting"
                )
                stood = await self._ensure_standing_before_move(
                    sleeping_hint=sleeping_hint,
                )
                if stood and not self.is_stopped():
                    if hasattr(self.gate, "clear_cooldown"):
                        self.gate.clear_cooldown(move_cd_key.lower())
                    if prev_key:
                        canon_dir = CANON_DIR.get(
                            direction.strip().lower(), direction.strip().lower()
                        )
                        ex_tmp = self.db.get_room_exit(prev_key, canon_dir)
                        if (
                            ex_tmp
                            and ex_tmp.get("failure_category") == "temporary_failure"
                            and ex_tmp.get("failure_reason") == "not_standing"
                            and not ex_tmp.get("blocked_reason")
                        ):
                            self.db.clear_exit_failure(prev_key, canon_dir)
                    ok, outcome, lines, new_vnum = await self._run_via_gate(
                        direction, cooldown_key=move_cd_key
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
            if prev_key and outcome in ("refused_move", "failed"):
                ex_cur = self.db.get_room_exit(prev_key, direction)
                cls_fail = classify_exit_failure(lines or ["unknown_failure"], fallback_outcome="unknown_failure")
                if cls_fail.get("reason") == "climb_slip":
                    self.db.mark_exit_climb_or_fly(prev_key, direction, climb_skill=True)
                    self.db.upsert_process_lesson(
                        domain="navigation",
                        scope=f"exit:{prev_key}:{direction}",
                        lesson_key=f"climb_slip::{prev_key}::{direction}",
                        trigger_condition="climb_slip_or_grip_lost",
                        action={"type": "temporary_cooldown_or_fly_bypass", "direction": direction},
                        wins_delta=1,
                        evidence={"room_key": prev_key, "direction": direction},
                    )
                elif (
                    ex_cur
                    and ex_cur.get("to_room_key")
                    and cls_fail.get("category") == "permanent_blocked"
                ):
                    # Opposite direction refused permanently -> mark reverse edge one-way
                    opp = OPPOSITE_DIR.get(direction.strip().lower())
                    if opp:
                        self.db.mark_exit_one_way(ex_cur["to_room_key"], opp)

                already_recorded = bool(
                    ex_cur and (ex_cur.get("failure_category") or ex_cur.get("blocked_reason"))
                )
                if outcome == "refused_move" and not already_recorded:
                    self.db.record_exit_failure(
                        prev_key,
                        direction,
                        lines or ["unknown_failure"],
                        fallback_outcome="unknown_failure",
                        now_utc=self._now_utc(),
                    )
            return False, prev_key

        # Silent no-response detection: no exits line, no descriptive failure line, stayed in same vnum
        if (
            prev_key
            and not has_exits_line
            and (stayed_same_vnum or synthetic_mode)
            and not non_exit_text
        ):
            self.db.record_silent_exit_refusal(
                prev_key,
                direction,
                max_silent_refusals=3,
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
            cls_non = self.db.record_exit_failure(
                prev_key,
                direction,
                lines,
                fallback_outcome="unknown_failure",
                now_utc=self._now_utc(),
            )
            if cls_non.get("reason") == "climb_slip":
                self.db.mark_exit_climb_or_fly(prev_key, direction, climb_skill=True)
            return False, prev_key

        area_hint = prev_room["area"] if prev_room else "Unknown Area"
        parsed = parse_look_block(lines, fallback_area=area_hint)
        joined_move_low = "\n".join(strip_ansi(l).strip().lower() for l in (lines or []))
        if not self._is_usable_look_parse(parsed, joined_move_low):
            logger.warning(
                "Unusable look parse after move '%s' (title=%r, exits=%r); re-syncing via look.",
                direction,
                parsed.title,
                parsed.exits_raw,
            )
            synced_key = await self.sync_current_room(current_area=area_hint)
            return False, (synced_key or prev_key)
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

        exp_matched_room: Optional[dict[str, Any]] = None
        if synthetic_mode:
            if expected_to_key:
                exp_room = self.db.get_room(expected_to_key)
                if (
                    exp_room
                    and exp_room["title"] == parsed.title
                    and (
                        not (exp_room.get("exits_raw") or "")
                        or (exp_room.get("exits_raw") or "") == (parsed.exits_raw or "")
                    )
                ):
                    resolved_area = exp_room["area"]
                    matched_known_room = True
                    exp_matched_room = exp_room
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
            if exp_matched_room is not None and not exp_matched_room.get("is_synthetic_vnum"):
                eff_vnum = int(exp_matched_room["vnum"])
                effective_is_synthetic = False
            else:
                eff_vnum = synthetic_room_vnum(resolved_area, parsed.title, parsed.exits_raw)
                effective_is_synthetic = True
        else:
            effective_is_synthetic = False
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

        halluc_until = self.db.get_kv("hallucinating_until_utc")
        is_hallucinating = bool(halluc_until is not None and self._now_utc() < float(halluc_until))

        room_is_obscured = (
            parsed.title == "Unknown Room"
            or "pitch black" in (parsed.description or "").lower()
            or "too dark" in (parsed.description or "").lower()
        )
        if not is_hallucinating:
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
                is_synthetic_vnum=effective_is_synthetic,
                replace_mobs_seen=not room_is_obscured,
            )
        else:
            new_key = target_key if "target_key" in locals() else f"{eff_vnum}::{parsed.title}::{resolved_area}"

        desynced = False
        if expected_to_key is not None:
            if synthetic_mode and exp_matched_room is None:
                exp_room = self.db.get_room(expected_to_key)
                if exp_room is not None:
                    desynced = (
                        parsed.title != exp_room["title"]
                        or (bool(exp_room.get("exits_raw")) and (parsed.exits_raw or "") != (exp_room.get("exits_raw") or ""))
                        or new_key != expected_to_key
                    )
                else:
                    desynced = new_key != expected_to_key
            else:
                desynced = new_key != expected_to_key

        if is_hallucinating:
            logger.warning("Hallucination active during move '%s'; skipping map/edge mutation.", direction)
            self.current_room_key = expected_to_key or new_key
            return True, self.current_room_key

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
            walk_res = self.db.record_exit_walked(
                prev_key,
                direction,
                new_key,
                to_vnum=eff_vnum,
            )
            if walk_res.get("pending_mismatch"):
                self.db.upsert_process_lesson(
                    domain="navigation",
                    scope=f"exit:{prev_key}:{direction}",
                    lesson_key=f"lag_mismatch::{prev_key}::{direction}",
                    trigger_condition="walked_exit_dest_mismatch_single_sample",
                    action={"type": "require_2_confirmations_before_rewire", "candidate": new_key},
                    wins_delta=1,
                    evidence=walk_res,
                )
            # Detect one-way drop if destination has no exit back in opposite direction
            opp_dir = OPPOSITE_DIR.get(direction.strip().lower())
            parsed_dirs = {ex.direction.lower() for ex in parsed.exits}
            if opp_dir and parsed_dirs and opp_dir not in parsed_dirs:
                self.db.mark_exit_one_way(prev_key, direction)

        for ex in parsed.exits:
            self.db.upsert_room_exit(
                from_room_key=new_key,
                direction=ex.direction,
                door_name=ex.door_name,
                is_closed=ex.is_closed,
                is_locked=ex.is_locked,
            )

        self._log_floor_items(parsed.items_seen, new_key)
        self._record_room_mob_observations(
            new_key,
            eff_vnum,
            resolved_area,
            parsed.mobs_seen,
            reconcile_absences=not room_is_obscured,
            source="room_move",
        )
        await self._scan_hidden_content(new_key, parsed.description)
        self.discover_room_mechanics(
            new_key,
            parsed.description,
            parsed.items_seen,
            parsed.mobs_seen,
            lines,
            area=resolved_area,
        )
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

    def _record_room_mob_observations(
        self,
        room_key: str,
        room_vnum: Optional[int],
        area: str,
        mobs_seen: list[str],
        *,
        reconcile_absences: bool = True,
        source: str = "room_look",
    ) -> None:
        """Persist confirmed room mob sightings and mark previously present mobs absent when missing."""
        if not room_key:
            return
        seen_norms: set[str] = set()
        seen_clean: list[str] = []
        for raw_m in (mobs_seen or []):
            clean = clean_mob_presence_name(str(raw_m)) or str(raw_m).strip()
            if not clean or is_non_mob_entity(clean) or is_non_mob_entity(str(raw_m)):
                continue
            norm_m, _, _ = normalize_mob_identity(clean)
            eff_norm = norm_m or clean.lower()
            if eff_norm not in seen_norms:
                seen_norms.add(eff_norm)
                seen_clean.append(clean)
            if self.catalogue is not None and hasattr(self.catalogue, "record_mob_sighting"):
                self.catalogue.record_mob_sighting(
                    clean, room_key, room_vnum, area, source=source, state="confirmed_present"
                )
            else:
                self.db.upsert_mob(name=clean)
                self.db.record_mob_spawn(
                    clean, room_key, room_vnum, area, source=source, state="confirmed_present"
                )

        if reconcile_absences and hasattr(self.db, "get_mob_spawns") and hasattr(self.db, "record_mob_absent_or_killed"):
            for sp in self.db.get_mob_spawns(room_key=room_key):
                sp_state = str(sp.get("state") or "")
                if sp_state not in ("confirmed_present", "respawn_confirmed", "observed_in_room"):
                    continue
                sp_norm = str(sp.get("norm_mob_name") or "").strip().lower()
                if not sp_norm:
                    sp_norm, _, _ = normalize_mob_identity(str(sp.get("mob_name") or ""))
                if sp_norm and sp_norm not in seen_norms:
                    self.db.record_mob_absent_or_killed(
                        str(sp["mob_name"]), room_key, reason="absent", area=area
                    )

    def _is_yigos_east_forbidden(self, room_key: str) -> bool:
        if not self.db.is_yigos_room(room_key):
            return False
        lvl = self.db.get_character_state().get("level")
        return lvl is None or int(lvl) < self.ankheg_min_level

    @staticmethod
    def _report_blocks_mapping(rep: Any) -> bool:
        if getattr(rep, "ready", False) or getattr(rep, "recommended_action", "") == "proceed":
            return False
        eff_lvl = int((getattr(rep, "details", None) or {}).get("area_level") or 1)
        if (
            getattr(rep, "safe", False)
            and getattr(rep, "resources_ok", False)
            and getattr(rep, "recommended_action", "") in ("restock_heals", "gear_up")
            and eff_lvl <= 4
        ):
            return False
        return True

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
                    if self._report_blocks_mapping(rep_cur):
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
                ok_prov, _ = self.check_provision_below(cur_key, str(ex["direction"]))
                if not ok_prov:
                    continue
                if ex.get("to_room_key"):
                    if not self._is_room_enterable(ex["to_room_key"]):
                        continue
                    if self.area_readiness is not None:
                        known_dest = self.db.get_room(ex["to_room_key"])
                        if known_dest and known_dest.get("area"):
                            rep_kd = self.area_readiness.evaluate_area_for_mapping(known_dest["area"])
                            if self._report_blocks_mapping(rep_kd):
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
                        if self._report_blocks_mapping(dest_rep):
                            area_unready = True
                    if dest_room and (
                        ((dest_room.get("dangerous") or dest_room.get("aggro_on_entry")) and not self._is_room_enterable(dest_key))
                        or too_high
                        or area_unready
                    ):
                        back_path = find_shortest_path(
                            self.db, dest_key, cur_key, avoid_dangerous=False, escape=True, allow_loose_reverse=True, now_utc=self._now_utc()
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
                    allow_loose_reverse=True,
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
            if not best_path:
                best_path = self.find_flood_fill_frontier(cur_key)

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

    def find_flood_fill_frontier(
        self,
        start_room_key: Optional[str] = None,
        *,
        max_rooms: int = 250,
    ) -> Optional[list[tuple[str, str]]]:
        """BFS flood-fill across verified safe exits to reach the nearest room with unexplored exits."""
        start = start_room_key or self.current_room_key or self.db.get_character_state().get("room_key")
        if not start:
            return None
        now_utc = self._now_utc()
        unexplored_rooms = set(
            self.db.find_rooms_with_unexplored_exits(now_utc=now_utc, include_reprobable=True)
        )
        unexplored_rooms.discard(start)
        if not unexplored_rooms:
            return None

        adj, room_meta = self.db.get_verified_adjacency()
        safe_lvl = self._safe_level_limit()
        from collections import deque as _deque

        q: _deque[str] = _deque([start])
        prev: dict[str, tuple[str, str]] = {}
        visited: set[str] = {start}
        explored_count = 0

        while q and explored_count < max_rooms:
            cur = q.popleft()
            explored_count += 1
            if cur in unexplored_rooms and cur != start:
                path: list[tuple[str, str]] = []
                node = cur
                while node != start:
                    p_node, d = prev[node]
                    path.append((d, node))
                    node = p_node
                path.reverse()
                return path
            for edge in adj.get(cur, ()):
                if edge.get("is_permanent") or edge.get("is_locked") or edge.get("blocked_reason"):
                    continue
                nxt = str(edge.get("to_room_key") or "")
                if not nxt or nxt in visited:
                    continue
                if edge.get("direction", "").lower() == "east" and self._is_yigos_east_forbidden(cur):
                    continue
                if not self._is_room_enterable(nxt):
                    continue
                rec_min = edge.get("to_rec_min_level")
                if safe_lvl is not None and rec_min is not None and rec_min > safe_lvl:
                    continue
                if self.area_readiness is not None:
                    to_area = (room_meta.get(nxt) or {}).get("area")
                    if to_area:
                        rep = self.area_readiness.evaluate_area_for_mapping(str(to_area))
                        if self._report_blocks_mapping(rep):
                            continue
                visited.add(nxt)
                prev[nxt] = (cur, str(edge["direction"]))
                q.append(nxt)
        return None

    def find_escape_path(
        self,
        start_room_key: Optional[str] = None,
    ) -> Optional[list[tuple[str, str]]]:
        """Find an escape path (`escape=True`, `allow_loose_reverse=True`) to nearest safe/hub room."""
        start = start_room_key or self.current_room_key or self.db.get_character_state().get("room_key")
        if not start:
            return None
        _, room_meta = self.db.get_verified_adjacency()
        hub_key = self.db.get_kv("recall_room_key")
        targets: list[str] = []
        if hub_key and hub_key != start:
            targets.append(str(hub_key))
        for rk, meta in room_meta.items():
            if rk == start or rk == hub_key:
                continue
            if meta.get("dangerous") or meta.get("aggro_on_entry") or meta.get("is_trap_pocket"):
                continue
            if self.db.is_room_quarantined(rk, now_utc=self._now_utc()):
                continue
            targets.append(rk)

        best: Optional[list[tuple[str, str]]] = None
        now_utc = self._now_utc()
        for tgt in targets[:40]:
            p = find_shortest_path(
                self.db,
                start,
                tgt,
                avoid_dangerous=True,
                escape=True,
                allow_loose_reverse=True,
                now_utc=now_utc,
            )
            if p is not None and (best is None or len(p) < len(best)):
                best = p
        return best

    async def escape_pocket(self, *, max_steps: int = 8) -> dict[str, Any]:
        """Escape from a trap/pocket room (or Limbo #2) via special triggers, escape BFS, or safe exits."""
        if self.is_stopped():
            return {"escaped": False, "reason": "stopped"}
        st_cur = self.db.get_character_state()
        cur_key = self.current_room_key or st_cur.get("room_key")
        if not cur_key:
            return {"escaped": False, "reason": "no_current_room"}
        rm = self.db.get_room(cur_key)
        cur_vnum = (rm or {}).get("vnum") if rm else st_cur.get("room_vnum")
        cur_title_low = str((rm or {}).get("title") or "").strip().lower()
        cur_area = (rm or {}).get("area") or st_cur.get("room_area")

        # Special Limbo (#2) void recovery: wake + stand + myrlith
        if cur_vnum == 2 or st_cur.get("room_vnum") == 2 or cur_title_low == "limbo":
            for lcmd in ("wake", "stand", "myrlith"):
                if self.is_stopped():
                    return {"escaped": False, "reason": "stopped"}
                try:
                    await self._run_via_gate(
                        lcmd, cooldown_key=f"mapper:limbo:{lcmd}", respect_cooldown=False
                    )
                except Exception:
                    pass
            synced_limbo = await self.sync_current_room()
            st_after = self.db.get_character_state()
            after_vnum = st_after.get("room_vnum")
            after_title_low = str(st_after.get("room_title") or "").strip().lower()
            left_limbo = (
                bool(synced_limbo)
                and after_vnum != 2
                and after_title_low != "limbo"
                and (synced_limbo != cur_key or st_cur.get("room_vnum") == 2)
            )
            if left_limbo:
                if self.area_readiness is not None and cur_area:
                    self.area_readiness.record_verified_area_escape(str(cur_area), method="limbo_myrlith")
                return {"escaped": True, "method": "limbo_myrlith", "room_key": synced_limbo}

        self.db.mark_room_trap_pocket(cur_key)

        trig_cmds: list[str] = []
        if rm and rm.get("trap_escape_cmd"):
            trig_cmds.append(str(rm["trap_escape_cmd"]))
        for tr in self.db.get_room_special_triggers(cur_key):
            cmd = str(tr.get("trigger_command") or "").strip()
            if cmd and cmd not in trig_cmds:
                trig_cmds.append(cmd)

        for cmd in trig_cmds:
            if self.is_stopped():
                return {"escaped": False, "reason": "stopped"}
            ok_t, _, _, _ = await self._run_via_gate(cmd, cooldown_key=f"mapper:trap_esc:{cur_key}:{cmd}")
            if ok_t:
                synced = await self.sync_current_room()
                dest_after_trigger = self.db.get_room(synced) if synced else None
                trigger_destination_safe = bool(
                    synced and synced != cur_key and dest_after_trigger
                    and not dest_after_trigger.get("dangerous")
                    and not dest_after_trigger.get("aggro_on_entry")
                    and not dest_after_trigger.get("is_trap_pocket")
                    and not self.db.is_room_quarantined(synced, now_utc=self._now_utc())
                )
                if trigger_destination_safe:
                    self.db.upsert_room_special_trigger(
                        room_key=cur_key,
                        trigger_command=cmd,
                        trigger_type="trap_escape",
                        dest_room_key=synced,
                        success=True,
                        last_used_ts=self._now_utc(),
                    )
                    if self.area_readiness is not None and cur_area:
                        self.area_readiness.record_verified_area_escape(str(cur_area), method=f"trigger:{cmd}")
                    return {"escaped": True, "method": "trigger_command", "command": cmd, "room_key": synced}

        esc_path = self.find_escape_path(cur_key)
        if esc_path:
            steps = 0
            for d, dest in esc_path[:max_steps]:
                if self.is_stopped():
                    break
                ok_m, new_k = await self.step_move(
                    d, expected_to_key=dest, allow_one_way_escape=True
                )
                if ok_m:
                    steps += 1
                else:
                    break
            reached_escape_goal = bool(
                len(esc_path) <= max(0, int(max_steps))
                and steps == len(esc_path)
                and self.current_room_key == esc_path[-1][1]
            )
            reached_room = self.db.get_room(self.current_room_key) if self.current_room_key else None
            reached_safe_room = bool(
                reached_escape_goal and reached_room
                and not reached_room.get("dangerous")
                and not reached_room.get("aggro_on_entry")
                and not reached_room.get("is_trap_pocket")
                and not self.db.is_room_quarantined(self.current_room_key, now_utc=self._now_utc())
            )
            if reached_safe_room:
                if self.area_readiness is not None and cur_area:
                    self.area_readiness.record_verified_area_escape(str(cur_area), method="escape_bfs")
                return {"escaped": True, "method": "escape_bfs", "steps": steps, "room_key": self.current_room_key}
            if steps or (self.current_room_key and self.current_room_key != cur_key):
                return {
                    "escaped": False,
                    "reason": "escape_path_incomplete_or_destination_not_safe",
                    "steps": steps,
                    "room_key": self.current_room_key,
                    "expected_room_key": esc_path[-1][1],
                }

        # Last-resort directional probe of unblocked exits in pocket room
        for ex in self.db.get_room_exits(cur_key):
            if self.is_stopped():
                break
            if ex.get("is_permanent") or ex.get("is_locked"):
                continue
            ok_m, new_k = await self.step_move(
                str(ex["direction"]), allow_one_way_escape=True
            )
            if ok_m and new_k and new_k != cur_key:
                dest_probe = self.db.get_room(new_k)
                probe_destination_safe = bool(
                    dest_probe
                    and not dest_probe.get("dangerous")
                    and not dest_probe.get("aggro_on_entry")
                    and not dest_probe.get("is_trap_pocket")
                    and not self.db.is_room_quarantined(new_k, now_utc=self._now_utc())
                )
                if probe_destination_safe:
                    if self.area_readiness is not None and cur_area:
                        self.area_readiness.record_verified_area_escape(str(cur_area), method=f"probe_exit:{ex['direction']}")
                    return {"escaped": True, "method": "probe_exit", "direction": ex["direction"], "room_key": new_k}
                return {"escaped": False, "reason": "probe_moved_but_destination_not_safe", "direction": ex["direction"], "room_key": new_k}

        return {"escaped": False, "reason": "trapped_no_exit_found"}

    async def navigate_for_survival(
        self,
        goal_room_key: str,
        *,
        max_steps: int = 40,
    ) -> dict[str, Any]:
        """Navigate urgent survival/bank/fountain/corpse trips (`SURVIVAL_TRIPS` transit)."""
        start = self.current_room_key or self.db.get_character_state().get("room_key")
        if not start:
            return {"arrived": False, "reason": "no_current_room", "steps": 0}
        if start == goal_room_key:
            return {"arrived": True, "reason": "already_there", "steps": 0}
        st = self.db.get_character_state()
        char_lvl = int(st["level"]) if st.get("level") is not None else None
        path = find_shortest_path(
            self.db,
            start,
            goal_room_key,
            max_safe_level=(char_lvl + 2) if char_lvl is not None else None,
            avoid_dangerous=True,
            char_level=char_lvl,
            ankheg_min_level=self.ankheg_min_level,
            now_utc=self._now_utc(),
            allow_survival_transit=True,
        )
        if not path:
            return {"arrived": False, "reason": "no_path", "steps": 0}
        steps = 0
        for d, nxt in path[:max_steps]:
            if self.is_stopped():
                return {"arrived": False, "reason": "stopped", "steps": steps}
            ok_m, _ = await self.step_move(d, expected_to_key=nxt)
            if not ok_m:
                return {"arrived": False, "reason": f"move_failed:{d}", "steps": steps}
            steps += 1
        return {
            "arrived": self.current_room_key == goal_room_key,
            "reason": "ok" if self.current_room_key == goal_room_key else "incomplete",
            "steps": steps,
        }

    def discover_room_mechanics(
        self,
        room_key: str,
        description: str,
        items_seen: Optional[list[str]] = None,
        mobs_seen: Optional[list[str]] = None,
        raw_lines: Optional[list[str]] = None,
        *,
        area: Optional[str] = None,
    ) -> dict[str, Any]:
        """Extract and persist special 'Type <CMD>' triggers, portals, and ships/ferries/airships from room look."""
        if not room_key:
            return {"triggers": [], "portals": [], "transports": []}
        combined_lines: list[str] = []
        if description:
            combined_lines.extend(str(description).splitlines())
        for item in (items_seen or []):
            combined_lines.append(str(item))
        for mob in (mobs_seen or []):
            combined_lines.append(str(mob))
        for raw in (raw_lines or []):
            combined_lines.append(strip_ansi(str(raw)))
        combined_text = "\n".join(combined_lines)

        triggers_found = extract_special_triggers(combined_lines)
        for tr in triggers_found:
            self.db.upsert_room_special_trigger(
                room_key=room_key,
                trigger_command=tr["command"],
                trigger_type="type_prompt",
                hint_text=tr["hint_text"],
            )

        portals_found: list[str] = []
        portal_pool = list(items_seen or [])
        if description:
            portal_pool.append(description)
        for snippet in portal_pool:
            low_sn = str(snippet or "").lower()
            if "message board" in low_sn or "chest of" in low_sn:
                continue
            m_p = _PORTAL_NOUN_RE.search(str(snippet or ""))
            if not m_p:
                continue
            kw = m_p.group(1).strip().lower()
            enter_cmd = f"enter {kw}"
            m_lvl = _PORTAL_LVL_RE.search(str(snippet or ""))
            min_lvl = int(m_lvl.group(1)) if m_lvl else None
            if enter_cmd not in portals_found:
                portals_found.append(enter_cmd)
            self.db.upsert_discovered_portal(
                room_key=room_key,
                keyword=kw,
                enter_command=enter_cmd,
                min_level=min_lvl,
                notes=str(snippet)[:180],
            )

        transports_found: list[str] = []
        fare_copper = parse_fare_copper(combined_text)
        transport_sources = list(items_seen or []) + list(mobs_seen or []) + ([description] if description else [])
        for snippet in transport_sources:
            m_tr = _TRANSPORT_TYPE_RE.search(str(snippet or ""))
            if not m_tr:
                continue
            ttype = m_tr.group(1).strip().lower()
            # Prefer explicit Type <CMD> board/sail trigger if present alongside transport
            board_cmd = f"board {ttype}"
            for tr in triggers_found:
                if any(v in tr["command"] for v in ("board", "sail", "embark", "ride", ttype)):
                    board_cmd = tr["command"]
                    break
            if board_cmd not in transports_found:
                transports_found.append(board_cmd)
            self.db.upsert_discovered_transport(
                room_key=room_key,
                transport_type=ttype,
                transport_name=str(snippet).strip()[:120],
                board_command=board_cmd,
                fare_copper=fare_copper,
                wait_cue="In just a second" if TRANSPORT_WAIT_RE.search(combined_text) else None,
                dock_cue="We have docked" if TRANSPORT_DOCK_RE.search(combined_text) else None,
            )

        return {
            "triggers": [t["command"] for t in triggers_found],
            "portals": portals_found,
            "transports": transports_found,
            "area": area,
        }

    async def execute_room_special_trigger(
        self,
        room_key: Optional[str] = None,
        trigger_cmd: Optional[str] = None,
    ) -> dict[str, Any]:
        """Execute a discovered 'Type <CMD> to ...' special trigger strictly through CommandGate."""
        if self.is_stopped():
            return {"executed": False, "reason": "stopped"}
        cur_key = room_key or self.current_room_key or self.db.get_character_state().get("room_key")
        if not cur_key:
            return {"executed": False, "reason": "no_current_room"}
        triggers = self.db.get_room_special_triggers(cur_key)
        cmd = str(trigger_cmd or "").strip()
        if not cmd and triggers:
            cmd = str(triggers[0]["trigger_command"] or "").strip()
        if not cmd:
            return {"executed": False, "reason": "no_trigger_command"}

        ok_t, outcome_t, lines_t, _ = await self._run_via_gate(
            cmd, cooldown_key=f"mapper:special:{cur_key}:{cmd}"
        )
        if self.is_stopped():
            return {"executed": False, "reason": "stopped"}
        txt_low = " ".join(strip_ansi(l) for l in (lines_t or [])).lower()
        failed_phrase = CommandGate.match_failure_phrase(lines_t or [])
        if not ok_t or failed_phrase is not None or "huh?" in txt_low:
            self.db.upsert_room_special_trigger(
                room_key=cur_key,
                trigger_command=cmd,
                success=False,
                last_used_ts=self._now_utc(),
            )
            return {"executed": False, "reason": outcome_t or "command_failed", "command": cmd}

        new_key = await self.sync_current_room()
        moved = bool(new_key and new_key != cur_key)
        self.db.upsert_room_special_trigger(
            room_key=cur_key,
            trigger_command=cmd,
            dest_room_key=new_key if moved else None,
            success=True,
            last_used_ts=self._now_utc(),
        )
        return {
            "executed": True,
            "moved": moved,
            "command": cmd,
            "from_room_key": cur_key,
            "room_key": new_key,
        }

    async def traverse_portal(
        self,
        portal_or_cmd: Optional[str | dict[str, Any]] = None,
        *,
        cooldown_sec: float = 120.0,
    ) -> dict[str, Any]:
        """Safely enter a discovered portal with loop cooldown, level check, and area safety gate."""
        if self.is_stopped():
            return {"traversed": False, "reason": "stopped"}
        cur_key = self.current_room_key or self.db.get_character_state().get("room_key")
        if not cur_key:
            return {"traversed": False, "reason": "no_current_room"}

        portals = self.db.get_portals_from(cur_key)
        chosen: Optional[dict[str, Any]] = None
        if isinstance(portal_or_cmd, dict):
            chosen = portal_or_cmd
        elif isinstance(portal_or_cmd, str) and portal_or_cmd.strip():
            needle = portal_or_cmd.strip().lower()
            for p in portals:
                if needle in (str(p.get("enter_command") or "").lower(), str(p.get("keyword") or "").lower()):
                    chosen = p
                    break
            if chosen is None:
                chosen = {"room_key": cur_key, "keyword": needle.replace("enter ", ""), "enter_command": portal_or_cmd.strip()}
        elif portals:
            chosen = portals[0]

        if not chosen:
            return {"traversed": False, "reason": "no_portal_in_room"}

        now_utc = self._now_utc()
        last_used = chosen.get("last_used_ts")
        if last_used is not None and (now_utc - float(last_used)) < float(cooldown_sec):
            return {"traversed": False, "reason": "portal_loop_cooldown"}

        st = self.db.get_character_state()
        char_lvl = int(st["level"]) if st.get("level") is not None else None
        min_lvl = chosen.get("min_level")
        if min_lvl is not None and char_lvl is not None and char_lvl < int(min_lvl):
            return {"traversed": False, "reason": f"level_too_low:{char_lvl}<{min_lvl}"}

        dest_area = chosen.get("dest_area")
        if dest_area and self.area_readiness is not None and hasattr(self.area_readiness, "can_enter_area"):
            allowed, reasons, _ = self.area_readiness.can_enter_area(str(dest_area))
            if not allowed:
                return {"traversed": False, "reason": f"unsafe_dest_area:{', '.join(reasons or ['blocked'])}"}

        enter_cmd = str(chosen.get("enter_command") or f"enter {chosen.get('keyword') or 'portal'}").strip()
        ok_p, _, lines_p, _ = await self._run_via_gate(
            enter_cmd,
            cooldown_key=f"mapper:portal:{cur_key}:{enter_cmd}",
        )
        if self.is_stopped():
            return {"traversed": False, "reason": "stopped"}
        if not ok_p or CommandGate.match_failure_phrase(lines_p or []) is not None:
            return {"traversed": False, "reason": "portal_enter_failed", "command": enter_cmd}

        new_key = await self.sync_current_room()
        if not new_key or new_key == cur_key:
            return {"traversed": False, "reason": "no_room_change", "command": enter_cmd}

        dest_room = self.db.get_room(new_key)
        self.db.upsert_discovered_portal(
            room_key=cur_key,
            keyword=str(chosen.get("keyword") or enter_cmd.replace("enter ", "")),
            enter_command=enter_cmd,
            dest_room_key=new_key,
            dest_area=(dest_room or {}).get("area"),
            verified=True,
            last_used_ts=now_utc,
        )
        return {
            "traversed": True,
            "command": enter_cmd,
            "from_room_key": cur_key,
            "room_key": new_key,
            "dest_area": (dest_room or {}).get("area"),
        }

    async def board_transport(
        self,
        transport_or_cmd: Optional[str | dict[str, Any]] = None,
        *,
        min_reboard_interval: float = MIN_REBOARD_INTERVAL,
        max_wait_polls: int = 5,
        wait_poll_delay_sec: float = 0.05,
    ) -> dict[str, Any]:
        """Board a ship/ferry/airship with duplicate-trip cooldown, fare check, wait state, and dock resync."""
        if self.is_stopped():
            return {"boarded": False, "reason": "stopped"}
        cur_key = self.current_room_key or self.db.get_character_state().get("room_key")
        if not cur_key:
            return {"boarded": False, "reason": "no_current_room"}

        transports = self.db.get_transports_from(cur_key)
        chosen: Optional[dict[str, Any]] = None
        if isinstance(transport_or_cmd, dict):
            chosen = transport_or_cmd
        elif isinstance(transport_or_cmd, str) and transport_or_cmd.strip():
            needle = transport_or_cmd.strip().lower()
            for tr in transports:
                if needle in (
                    str(tr.get("board_command") or "").lower(),
                    str(tr.get("transport_type") or "").lower(),
                ):
                    chosen = tr
                    break
            if chosen is None:
                chosen = {
                    "room_key": cur_key,
                    "transport_type": "ship",
                    "board_command": transport_or_cmd.strip(),
                    "fare_copper": 0,
                }
        elif transports:
            chosen = transports[0]

        if not chosen:
            return {"boarded": False, "reason": "no_transport_in_room"}

        now_utc = self._now_utc()
        board_cmd = str(chosen.get("board_command") or f"board {chosen.get('transport_type') or 'ship'}").strip()
        last_used = chosen.get("last_used_ts")
        if last_used is None:
            trip_kv = self.db.get_kv("last_transport_trip") or {}
            if (
                isinstance(trip_kv, dict)
                and trip_kv.get("room_key") == cur_key
                and trip_kv.get("board_command") == board_cmd
            ):
                last_used = trip_kv.get("ts")

        if last_used is not None and (now_utc - float(last_used)) < float(min_reboard_interval):
            self.db.upsert_process_lesson(
                domain="navigation",
                scope=f"transport:{cur_key}:{board_cmd}",
                lesson_key=f"duplicate_trip_blocked::{cur_key}::{board_cmd}",
                trigger_condition="duplicate_trip_blocked",
                action={"type": "enforce_min_reboard_interval", "min_reboard_interval": min_reboard_interval},
                wins_delta=1,
                evidence={"room_key": cur_key, "board_command": board_cmd},
            )
            return {"boarded": False, "reason": "duplicate_trip_blocked"}

        st = self.db.get_character_state()
        fare_copper = int(chosen.get("fare_copper") or 0)
        avail_copper = int(st.get("total_copper") or 0)
        if avail_copper <= 0 and int(st.get("gold") or 0) > 0:
            avail_copper = int(st.get("gold") or 0) * 100
        if fare_copper > 0 and avail_copper < fare_copper:
            return {
                "boarded": False,
                "reason": "insufficient_fare",
                "fare_copper": fare_copper,
                "available_copper": avail_copper,
            }

        ok_b, outcome_b, lines_b, _ = await self._run_via_gate(
            board_cmd,
            cooldown_key=f"mapper:board:{cur_key}:{board_cmd}",
        )
        if self.is_stopped() or outcome_b == "stopped":
            return {"boarded": False, "reason": "stopped"}
        if not ok_b or CommandGate.match_failure_phrase(lines_b or []) is not None:
            return {"boarded": False, "reason": "board_command_failed", "command": board_cmd}

        joined_b = "\n".join(strip_ansi(l) for l in (lines_b or []))
        waiting = bool(TRANSPORT_WAIT_RE.search(joined_b))
        docked = bool(TRANSPORT_DOCK_RE.search(joined_b))

        polls = 0
        while waiting and not docked and polls < max(0, int(max_wait_polls)) and not self.is_stopped():
            polls += 1
            if wait_poll_delay_sec > 0:
                import asyncio as _asyncio
                await _asyncio.sleep(float(wait_poll_delay_sec))
            if self.is_stopped():
                return {"boarded": False, "reason": "stopped"}
            ok_l, _, lines_l, _ = await self._run_via_gate(
                "look",
                cooldown_key=f"mapper:dock_wait:{cur_key}:{polls}",
                respect_cooldown=False,
            )
            joined_l = "\n".join(strip_ansi(l) for l in (lines_l or []))
            if ok_l and TRANSPORT_DOCK_RE.search(joined_l):
                docked = True
                break

        new_key = await self.sync_current_room()
        dest_room = self.db.get_room(new_key) if new_key else None
        room_changed = bool(new_key and new_key != cur_key)
        completed = bool(docked or room_changed)
        if completed:
            self.db.upsert_discovered_transport(
                room_key=cur_key,
                transport_type=str(chosen.get("transport_type") or "ship"),
                transport_name=chosen.get("transport_name"),
                board_command=board_cmd,
                dest_room_key=new_key if new_key != cur_key else None,
                dest_area=(dest_room or {}).get("area"),
                fare_copper=fare_copper,
                dock_cue="We have docked" if docked else None,
                verified=True,
                last_used_ts=now_utc,
            )
            self.db.set_kv(
                "last_transport_trip",
                {"room_key": cur_key, "board_command": board_cmd, "ts": now_utc},
            )
        return {
            "boarded": True,
            "waiting_seen": waiting,
            "docked": bool(docked),
            "room_changed": room_changed,
            "from_room_key": cur_key,
            "room_key": new_key,
            "dest_area": (dest_room or {}).get("area"),
        }

    # ------------------------------------------------------------------
    # Unified Travel Methods (Walk / Portals / Ships / Class Travel Spells / Recall)
    # ------------------------------------------------------------------
    _CLASS_TRAVEL_SPELLS: dict[str, dict[str, Any]] = {
        "word of recall": {
            "command": "cast 'word of recall'",
            "needs_target": False,
            "default_cost": 20,
            "kind": "recall_spell",
        },
        "astral walk": {
            "command": "cast 'astral walk' {target}",
            "needs_target": True,
            "default_cost": 45,
            "kind": "target_travel_spell",
        },
        "portal": {
            "command": "cast 'portal' {target}",
            "needs_target": True,
            "default_cost": 65,
            "kind": "target_travel_spell",
        },
        "gate": {
            "command": "cast 'gate' {target}",
            "needs_target": True,
            "default_cost": 55,
            "kind": "target_travel_spell",
        },
        "teleport": {
            "command": "cast 'teleport'",
            "needs_target": False,
            "default_cost": 35,
            "kind": "random_travel_spell",
        },
        "fly": {
            "command": "cast 'fly'",
            "needs_target": False,
            "default_cost": 15,
            "kind": "movement_buff_spell",
        },
    }

    def _learned_travel_spells(self, player_state: Optional[dict[str, Any]] = None) -> list[dict[str, Any]]:
        st = player_state or self.db.get_character_state()
        cname = st.get("char_name")
        cls = st.get("class_name")
        lvl = int(st.get("level") or 1)
        if not cname or not cls:
            return []
        learned: list[dict[str, Any]] = []
        for cs in self.db.get_character_skills(cname, cls):
            sk = str(cs.get("skill_name") or "").strip().lower()
            pct = int(cs.get("current_pct") or 0)
            ulvl = int(cs.get("unlocked_level") or 1)
            if sk in self._CLASS_TRAVEL_SPELLS and pct > 0 and ulvl <= lvl:
                meta = self._CLASS_TRAVEL_SPELLS[sk]
                learned.append(
                    {
                        "spell": sk,
                        "pct": pct,
                        "unlocked_level": ulvl,
                        "command_template": meta["command"],
                        "needs_target": bool(meta["needs_target"]),
                        "estimated_cost": int(meta["default_cost"]),
                        "kind": str(meta["kind"]),
                    }
                )
        learned.sort(key=lambda s: (-s["pct"], s["estimated_cost"], s["spell"]))
        return learned

    def plan_travel_methods(
        self,
        *,
        destination_area: Optional[str] = None,
        goal_room_key: Optional[str] = None,
        target_keyword: Optional[str] = None,
        world_intel: Optional[Any] = None,
    ) -> list[dict[str, Any]]:
        """Rank available travel methods for the active character cleanly without fabricating paths."""
        st = self.db.get_character_state()
        cur_key = self.current_room_key or st.get("room_key")
        lvl = int(st.get("level") or 1)
        res_cur = st.get("resource_cur")
        res_type = str(st.get("resource_type") or "mana").lower()
        mv_cur = st.get("mv_cur")
        now_u = self._now_utc()
        plans: list[dict[str, Any]] = []

        # 1. Verified walk path to goal room or safest mapped room in destination_area
        target_rk = goal_room_key
        walk_path: Optional[list[tuple[str, str]]] = None
        if cur_key:
            if target_rk and target_rk != cur_key:
                walk_path = find_shortest_path(
                    self.db,
                    cur_key,
                    target_rk,
                    avoid_dangerous=True,
                    char_level=lvl,
                    ankheg_min_level=self.ankheg_min_level,
                    now_utc=now_u,
                )
            elif destination_area and not target_rk:
                rows = self.db.conn.execute(
                    "SELECT room_key FROM rooms WHERE LOWER(area) = LOWER(?) AND dangerous = 0 ORDER BY visited DESC, vnum ASC LIMIT 12",
                    (destination_area.strip(),),
                ).fetchall()
                for r in rows:
                    rk = str(r["room_key"])
                    if rk == cur_key:
                        walk_path = []
                        target_rk = rk
                        break
                    p = find_shortest_path(
                        self.db,
                        cur_key,
                        rk,
                        avoid_dangerous=True,
                        char_level=lvl,
                        ankheg_min_level=self.ankheg_min_level,
                        now_utc=now_u,
                    )
                    if p:
                        walk_path = p
                        target_rk = rk
                        break

        if walk_path is not None and target_rk:
            mv_ok = (mv_cur is None) or (int(mv_cur) >= max(2, len(walk_path)))
            plans.append(
                {
                    "method": "walk_path",
                    "priority": 100.0 - min(40.0, len(walk_path) * 0.5),
                    "goal_room_key": target_rk,
                    "steps": len(walk_path),
                    "path": walk_path,
                    "feasible": mv_ok,
                    "restriction": None if mv_ok else "low_movement",
                }
            )

        # 2. Local portals, transports, and special triggers in current room
        if cur_key:
            for p in self.db.get_portals_from(cur_key):
                dest_a = str(p.get("dest_area") or "")
                min_l = p.get("min_level")
                lvl_ok = min_l is None or lvl >= int(min_l)
                matches_dest = bool(destination_area and dest_a.lower() == destination_area.lower())
                plans.append(
                    {
                        "method": "portal",
                        "command": p.get("enter_command") or f"enter {p.get('keyword') or 'portal'}",
                        "dest_area": dest_a or None,
                        "dest_room_key": p.get("dest_room_key"),
                        "priority": 88.0 if matches_dest else 52.0,
                        "feasible": lvl_ok,
                        "restriction": None if lvl_ok else f"min_level:{min_l}",
                    }
                )
            for tr in self.db.get_transports_from(cur_key):
                dest_a = str(tr.get("dest_area") or "")
                fare = int(tr.get("fare_copper") or 0)
                copper = int(st.get("total_copper") or 0)
                fare_ok = fare <= 0 or copper >= fare
                matches_dest = bool(destination_area and dest_a.lower() == destination_area.lower())
                plans.append(
                    {
                        "method": "transport",
                        "command": tr.get("board_command") or "board ship",
                        "dest_area": dest_a or None,
                        "dest_room_key": tr.get("dest_room_key"),
                        "fare_copper": fare,
                        "priority": 84.0 if matches_dest else 48.0,
                        "feasible": fare_ok,
                        "restriction": None if fare_ok else f"insufficient_fare:{fare}",
                    }
                )
            for trig in self.db.get_room_special_triggers(cur_key):
                plans.append(
                    {
                        "method": "special_trigger",
                        "command": trig.get("trigger_command"),
                        "dest_room_key": trig.get("dest_room_key"),
                        "priority": 70.0 if trig.get("dest_room_key") else 45.0,
                        "feasible": True,
                        "restriction": None,
                    }
                )

        # 3. Learned class travel spells (require practiced > 0%, resource buffer, not in combat)
        in_combat = bool(st.get("in_combat"))
        for sp in self._learned_travel_spells(st):
            needs_t = sp["needs_target"]
            tgt = target_keyword or destination_area or ""
            cost = int(sp["estimated_cost"])
            if res_type == "bp":
                affordable = res_cur is None or (int(res_cur) - cost) >= 25
            else:
                affordable = res_cur is None or int(res_cur) >= cost
            feasible = (not in_combat) and affordable and ((not needs_t) or bool(tgt))
            restriction = None
            if in_combat and sp["kind"] != "recall_spell":
                restriction = "in_combat"
            elif not affordable:
                restriction = f"low_{res_type}"
            elif needs_t and not tgt:
                restriction = "missing_target"
            cmd = sp["command_template"].format(target=tgt) if needs_t else sp["command_template"]
            prio = 68.0 if (needs_t and tgt) else (58.0 if sp["kind"] == "recall_spell" else 35.0)
            if sp["spell"] == "teleport":
                # Random teleport is low priority unless trapped
                prio = 20.0
            plans.append(
                {
                    "method": "travel_spell",
                    "spell": sp["spell"],
                    "command": cmd,
                    "pct": sp["pct"],
                    "estimated_cost": cost,
                    "priority": prio,
                    "feasible": feasible,
                    "restriction": restriction,
                }
            )

        # 4. WorldIntelligence travel methods (help/documented/observed routes)
        if destination_area and world_intel is not None and hasattr(world_intel, "find_travel_methods"):
            for tm in world_intel.find_travel_methods(destination_area):
                plans.append(
                    {
                        "method": "world_intel_route",
                        "route_method": tm.get("method"),
                        "conditions": tm.get("conditions") or {},
                        "provenance": tm.get("provenance"),
                        "confidence": tm.get("confidence"),
                        "priority": 60.0 + float(tm.get("confidence") or 0.0) * 10.0,
                        "feasible": True,
                        "restriction": None,
                    }
                )

        # 5. Recall command (recall / recall item) fallback to reach hub
        recall_ok = (mv_cur is None or int(mv_cur) >= 5)
        plans.append(
            {
                "method": "recall",
                "command": "recall",
                "dest_area": "Knat",
                "priority": 40.0 if (destination_area and destination_area.lower() == "knat") else 25.0,
                "feasible": recall_ok,
                "restriction": None if recall_ok else "low_movement",
            }
        )

        plans.sort(key=lambda p: (1 if p.get("feasible") else 0, float(p.get("priority") or 0.0)), reverse=True)
        return plans

    async def execute_travel_spell(
        self,
        spell_name: str,
        *,
        target: Optional[str] = None,
        world_intel: Optional[Any] = None,
    ) -> dict[str, Any]:
        """Cast a learned class travel spell via CommandGate, recording observed cost & destination."""
        if self.is_stopped():
            return {"traveled": False, "reason": "stopped"}
        sp_low = spell_name.strip().lower()
        meta = self._CLASS_TRAVEL_SPELLS.get(sp_low)
        if not meta:
            return {"traveled": False, "reason": f"unknown_travel_spell:{sp_low}"}

        before = self.db.get_character_state()
        learned = {s["spell"]: s for s in self._learned_travel_spells(before)}
        if sp_low not in learned:
            return {"traveled": False, "reason": f"spell_not_practiced:{sp_low}"}
        if bool(before.get("in_combat")) and meta["kind"] != "recall_spell":
            return {"traveled": False, "reason": "in_combat"}

        cost = int(learned[sp_low]["estimated_cost"])
        res_cur = before.get("resource_cur")
        res_type = str(before.get("resource_type") or "mana").lower()
        if res_cur is not None:
            if res_type == "bp" and (int(res_cur) - cost) < 25:
                return {"traveled": False, "reason": "bp_safety_buffer"}
            if int(res_cur) < cost:
                return {"traveled": False, "reason": f"insufficient_{res_type}"}

        if meta["needs_target"] and not (target and target.strip()):
            return {"traveled": False, "reason": "missing_target"}

        cmd = meta["command"].format(target=(target or "").strip()) if meta["needs_target"] else meta["command"]
        from_key = self.current_room_key or before.get("room_key")
        ok, outcome, lines, _ = await self._run_via_gate(
            cmd,
            cooldown_key=f"mapper:travel_spell:{sp_low}",
            respect_cooldown=False,
        )
        if self.is_stopped():
            return {"traveled": False, "reason": "stopped", "command": cmd}
        fail_phrase = CommandGate.match_failure_phrase(lines or [])
        joined_low = " ".join(strip_ansi(l) for l in (lines or [])).lower()
        if (not ok) or fail_phrase is not None or any(p in joined_low for p in ("lost your concentration", "you failed", "nobody here by that name", "can't seem to", "not enough mana")):
            if world_intel is not None and hasattr(world_intel, "record_fact"):
                try:
                    world_intel.record_fact(
                        "travel_method",
                        sp_low,
                        "last_failure",
                        fail_phrase or outcome or joined_low[:120],
                        source="live_travel",
                        provenance="live_observation",
                        confidence=0.65,
                    )
                except Exception:
                    pass
            return {
                "traveled": False,
                "command": cmd,
                "reason": fail_phrase or outcome or "spell_failed",
                "lines": lines,
            }

        new_key = await self.sync_current_room()
        after = self.db.get_character_state()
        moved = bool(new_key and new_key != from_key)
        dest_area = str(after.get("room_area") or "").strip()
        res_used = (
            max(0, int(before["resource_cur"]) - int(after["resource_cur"]))
            if (before.get("resource_cur") is not None and after.get("resource_cur") is not None)
            else None
        )
        if dest_area:
            self.db.upsert_world_relationship(
                "travel_method",
                sp_low,
                "travels_to",
                "area",
                dest_area,
                conditions={
                    "command": cmd,
                    "from_room": from_key,
                    "to_room": new_key,
                    "resource_cost": res_used,
                    "moved": moved,
                },
                source_topic=f"char:{str(before.get('char_name') or 'bot').lower()}",
                provenance="live_observation",
                confidence=0.75 if moved else 0.55,
            )
        return {
            "traveled": moved or (meta["kind"] == "movement_buff_spell"),
            "moved": moved,
            "command": cmd,
            "from_room_key": from_key,
            "room_key": new_key,
            "dest_area": dest_area or None,
            "resource_cost": res_used,
            "lines": lines,
        }

    async def navigate_to(
        self,
        goal_room_key: str,
        *,
        max_steps: int = 35,
        avoid_dangerous: bool = True,
        allow_cartobot: bool = True,
    ) -> dict[str, Any]:
        """Navigate step-by-step from the current room to `goal_room_key` via verified/Cartobot routes."""
        if self.is_stopped():
            return {"arrived": False, "steps": 0, "reason": "stopped"}
        cur_key = self.current_room_key or self.db.get_character_state().get("room_key")
        if not cur_key:
            cur_key = await self.sync_current_room()
        if not cur_key:
            return {"arrived": False, "steps": 0, "reason": "no_current_room"}
        if cur_key == goal_room_key:
            return {"arrived": True, "steps": 0, "room_key": cur_key}

        st = self.db.get_character_state()
        char_lvl = int(st["level"]) if st.get("level") is not None else None
        now_u = self._now_utc()

        path = find_shortest_path(
            self.db,
            cur_key,
            goal_room_key,
            avoid_dangerous=avoid_dangerous,
            char_level=char_lvl,
            now_utc=now_u,
        )
        uses_cartobot = False
        if not path and allow_cartobot:
            route = plan_world_route(
                self.db,
                cur_key,
                goal_room_key,
                allow_cartobot=True,
                avoid_dangerous=avoid_dangerous,
                char_level=char_lvl,
            )
            if route.get("found"):
                path = [
                    (str(d), str(rk))
                    for d, rk in (route.get("path") or [])
                ]
                uses_cartobot = bool(route.get("uses_cartobot"))

        if not path:
            return {
                "arrived": False,
                "steps": 0,
                "room_key": cur_key,
                "reason": "no_path_found",
            }

        limit = max(1, int(max_steps))
        steps_taken = 0
        for direction, next_key in path[:limit]:
            if self.is_stopped():
                return {
                    "arrived": False,
                    "steps": steps_taken,
                    "room_key": self.current_room_key or cur_key,
                    "reason": "stopped",
                }
            expect = None if (not next_key or str(next_key).startswith("cb_")) else str(next_key)
            ok_m, new_rk = await self.step_move(str(direction), expected_to_key=expect)
            steps_taken += 1
            if not ok_m:
                return {
                    "arrived": False,
                    "steps": steps_taken,
                    "room_key": new_rk or self.current_room_key or cur_key,
                    "reason": f"step_failed:{direction}",
                    "uses_cartobot": uses_cartobot,
                }
            cur_key = new_rk or self.current_room_key or cur_key
            if cur_key == goal_room_key:
                return {
                    "arrived": True,
                    "steps": steps_taken,
                    "room_key": cur_key,
                    "uses_cartobot": uses_cartobot,
                }

        arrived = (self.current_room_key or cur_key) == goal_room_key
        return {
            "arrived": arrived,
            "steps": steps_taken,
            "room_key": self.current_room_key or cur_key,
            "reason": "arrived" if arrived else "max_steps_reached",
            "uses_cartobot": uses_cartobot,
        }

    async def travel_to_destination(
        self,
        *,
        destination_area: Optional[str] = None,
        goal_room_key: Optional[str] = None,
        ladder: Optional[Any] = None,
        world_intel: Optional[Any] = None,
        max_steps: int = 35,
    ) -> dict[str, Any]:
        """Travel to goal room or area using walk path -> portals/transports -> route hints -> recall/spells."""
        if self.is_stopped():
            return {"arrived": False, "reason": "stopped"}
        cur_key = self.current_room_key or self.db.get_character_state().get("room_key")
        cur_area = str(self.db.get_character_state().get("room_area") or "").strip()

        def requested_destination_reached(room_key: Optional[str], area_name: Optional[str]) -> bool:
            if goal_room_key:
                return bool(room_key and str(room_key) == str(goal_room_key))
            return bool(
                destination_area
                and str(area_name or "").strip().lower() == destination_area.strip().lower()
            )

        if goal_room_key and cur_key == goal_room_key:
            return {"arrived": True, "method": "already_there", "room_key": cur_key}
        if destination_area and (not goal_room_key) and cur_area.lower() == destination_area.lower():
            return {"arrived": True, "method": "already_in_area", "room_key": cur_key}

        plans = self.plan_travel_methods(
            destination_area=destination_area,
            goal_room_key=goal_room_key,
            world_intel=world_intel,
        )
        for p in plans:
            if not p.get("feasible"):
                continue
            m = p.get("method")
            if m == "walk_path" and p.get("goal_room_key"):
                res_nav = await self.navigate_to(str(p["goal_room_key"]), max_steps=max_steps)
                walk_state = self.db.get_character_state()
                if res_nav.get("arrived") and requested_destination_reached(
                    res_nav.get("room_key") or walk_state.get("room_key"),
                    walk_state.get("room_area"),
                ):
                    return {"arrived": True, "method": "walk_path", "destination_verified": True, **res_nav}
            elif m == "portal" and (
                (destination_area and str(p.get("dest_area") or "").lower() == destination_area.lower())
                or (goal_room_key and p.get("dest_room_key") == goal_room_key)
                or not p.get("dest_area")
            ):
                pres = await self.traverse_portal(str(p["command"]))
                if pres.get("traversed"):
                    portal_state = self.db.get_character_state()
                    if requested_destination_reached(
                        portal_state.get("room_key") or pres.get("room_key"),
                        portal_state.get("room_area"),
                    ):
                        return {"arrived": True, "method": "portal", "destination_verified": True, **pres}
            elif m == "transport" and (
                (destination_area and str(p.get("dest_area") or "").lower() == destination_area.lower())
                or (goal_room_key and p.get("dest_room_key") == goal_room_key)
            ):
                tres = await self.board_transport(str(p["command"]))
                actual_state = self.db.get_character_state()
                actual_room_key = str(actual_state.get("room_key") or tres.get("room_key") or "")
                actual_area = str(actual_state.get("room_area") or "").strip().lower()
                reached_requested = requested_destination_reached(actual_room_key, actual_area)
                if tres.get("boarded") and reached_requested:
                    return {
                        "arrived": True,
                        "method": "transport",
                        "destination_verified": True,
                        **tres,
                    }

        # Try ladder route hint when starting from/recalling to hub (e.g. Knat)
        if destination_area and ladder is not None and hasattr(ladder, "follow_route_hint"):
            lad_rows = self.db.get_area_ladder(destination_area)
            if lad_rows and lad_rows[0].get("route_hint"):
                hub = str(lad_rows[0].get("hub") or "Knat").strip()
                if cur_area.lower() != hub.lower():
                    # Try word of recall or recall to hub first if safe
                    learned = {s["spell"] for s in self._learned_travel_spells()}
                    if "word of recall" in learned:
                        await self.execute_travel_spell("word of recall", world_intel=world_intel)
                    else:
                        await self._run_via_gate("recall", cooldown_key="mapper:recall_for_route")
                        await self.sync_current_room()
                    cur_area = str(self.db.get_character_state().get("room_area") or "").strip()
                if cur_area.lower() == hub.lower():
                    hres = await ladder.follow_route_hint(destination_area, mapper=self)
                    if hres.get("arrived"):
                        if goal_room_key:
                            hnav = await self.navigate_to(str(goal_room_key), max_steps=max_steps)
                            hstate = self.db.get_character_state()
                            if hnav.get("arrived") and requested_destination_reached(
                                hnav.get("room_key") or hstate.get("room_key"),
                                hstate.get("room_area"),
                            ):
                                return {
                                    "arrived": True,
                                    "method": "route_hint_then_walk",
                                    "destination_verified": True,
                                    "route_hint": hres,
                                    **hnav,
                                }
                        else:
                            return {"arrived": True, "method": "route_hint", "destination_verified": True, **hres}

        # Fallback: word of recall toward hub if destination is hub/Knat
        if destination_area and destination_area.lower() == "knat":
            learned = {s["spell"] for s in self._learned_travel_spells()}
            if "word of recall" in learned:
                sres = await self.execute_travel_spell("word of recall", world_intel=world_intel)
                if sres.get("moved"):
                    spell_state = self.db.get_character_state()
                    if goal_room_key:
                        spell_nav = await self.navigate_to(str(goal_room_key), max_steps=max_steps)
                        spell_state = self.db.get_character_state()
                        if spell_nav.get("arrived") and requested_destination_reached(
                            spell_nav.get("room_key") or spell_state.get("room_key"),
                            spell_state.get("room_area"),
                        ):
                            return {"arrived": True, "method": "recall_then_walk", "destination_verified": True, **spell_nav}
                    elif requested_destination_reached(
                        spell_state.get("room_key"), spell_state.get("room_area")
                    ):
                        return {"arrived": True, "method": "word of recall", "destination_verified": True, **sres}
            ok_r, _, _, _ = await self._run_via_gate("recall", cooldown_key="mapper:recall_dest")
            new_rk = await self.sync_current_room() if ok_r else None
            if new_rk and str(self.db.get_character_state().get("room_area") or "").lower() == "knat":
                if goal_room_key:
                    recall_nav = await self.navigate_to(str(goal_room_key), max_steps=max_steps)
                    recall_state = self.db.get_character_state()
                    if recall_nav.get("arrived") and requested_destination_reached(
                        recall_nav.get("room_key") or recall_state.get("room_key"),
                        recall_state.get("room_area"),
                    ):
                        return {"arrived": True, "method": "recall_then_walk", "destination_verified": True, **recall_nav}
                elif requested_destination_reached(new_rk, self.db.get_character_state().get("room_area")):
                    return {"arrived": True, "method": "recall", "destination_verified": True, "room_key": new_rk}

        return {"arrived": False, "reason": "no_verified_route_to_destination", "plans_considered": len(plans)}

    def find_nearest_healer_or_sanctuary(
        self,
        start_room_key: Optional[str] = None,
        *,
        allow_cartobot: bool = True,
    ) -> Optional[dict[str, Any]]:
        """Locate the nearest reachable healer, sanctuary, temple, or safe hub room."""
        start = start_room_key or self.current_room_key or self.db.get_character_state().get("room_key")
        if not start:
            return None
        _, meta = self.db.get_unified_adjacency(
            include_cartobot=allow_cartobot,
            include_unverified=allow_cartobot,
        )
        recall_rk = self.db.get_kv("recall_room_key")
        candidates: list[tuple[int, str, dict[str, Any]]] = []
        for rk, m in meta.items():
            if m.get("dangerous") or m.get("aggro_on_entry") or m.get("is_trap_pocket"):
                continue
            title_low = str(m.get("title") or "").lower()
            cb_flags = str(m.get("cartobot_flags") or "").lower()
            is_healer = bool(m.get("is_healer") or ("healer" in title_low) or ("healer" in cb_flags))
            is_sanctuary = bool(
                m.get("is_no_fight")
                or m.get("is_hub_room")
                or (recall_rk and rk == str(recall_rk))
                or any(w in title_low for w in ("sanctuary", "temple", "shrine", "cleric", "chapel"))
            )
            if not (is_healer or is_sanctuary):
                continue
            prio = 0 if is_healer else 1
            candidates.append((prio, rk, m))

        if not candidates:
            return None

        best: Optional[dict[str, Any]] = None
        now_u = self._now_utc()
        for prio, rk, m in candidates:
            route = plan_world_route(
                self.db,
                start,
                rk,
                allow_cartobot=allow_cartobot,
                avoid_dangerous=True,
            )
            if not route.get("found"):
                continue
            steps = int(route.get("steps") or 0)
            rank = (0 if route.get("verified_only") else 1, prio, steps)
            if best is None or rank < best["_rank"]:
                best = {
                    "_rank": rank,
                    "room_key": rk,
                    "vnum": m.get("vnum"),
                    "title": m.get("title"),
                    "area": m.get("area"),
                    "is_healer": bool(m.get("is_healer") or "healer" in str(m.get("title") or "").lower()),
                    "is_no_fight": bool(m.get("is_no_fight")),
                    "verified_only": bool(route.get("verified_only")),
                    "uses_cartobot": bool(route.get("uses_cartobot")),
                    "steps": steps,
                    "path": route.get("path") or [],
                    "now_utc": now_u,
                }
        if best is not None:
            best.pop("_rank", None)
        return best

    def plan_route_to_area(
        self,
        area_name: str,
        *,
        start_room_key: Optional[str] = None,
        allow_cartobot: bool = True,
        exclude_edges: Optional[set[tuple[str, str]]] = None,
    ) -> dict[str, Any]:
        """Plan the best verified or Cartobot-assisted route into `area_name`."""
        start = start_room_key or self.current_room_key or self.db.get_character_state().get("room_key")
        if not start:
            return {"found": False, "area": area_name, "reason": "no_current_room"}
        _, meta = self.db.get_unified_adjacency(
            include_cartobot=allow_cartobot,
            include_unverified=allow_cartobot,
        )
        alow = area_name.strip().lower()
        targets = [
            (rk, m)
            for rk, m in meta.items()
            if str(m.get("area") or "").strip().lower() == alow
            and not m.get("dangerous")
            and not m.get("aggro_on_entry")
            and not m.get("is_trap_pocket")
        ]
        if not targets:
            return {"found": False, "area": area_name, "reason": "no_known_safe_rooms_in_area"}

        targets.sort(
            key=lambda item: (
                0 if not item[1].get("is_virtual_cartobot") else 1,
                0 if item[1].get("visited") else 1,
                int(item[1].get("vnum") or 999999),
            )
        )
        best_route: Optional[dict[str, Any]] = None
        for rk, m in targets[:15]:
            route = plan_world_route(
                self.db,
                start,
                rk,
                allow_cartobot=allow_cartobot,
                avoid_dangerous=True,
                exclude_edges=exclude_edges,
            )
            if not route.get("found"):
                continue
            cand = {
                "found": True,
                "area": area_name,
                "room_key": rk,
                "vnum": m.get("vnum"),
                "title": m.get("title"),
                **route,
            }
            if best_route is None:
                best_route = cand
            elif (0 if cand["verified_only"] else 1, cand["steps"]) < (
                0 if best_route["verified_only"] else 1,
                best_route["steps"],
            ):
                best_route = cand
        return best_route or {"found": False, "area": area_name, "reason": "no_path_found"}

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
