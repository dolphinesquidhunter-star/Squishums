"""Exhaustive Dawn of Demise world intelligence, structured extraction, ASCII map
interpretation, cross-referenced entity graph, command capability catalogue,
contradiction ledger, and character-specific recommendation engine.

Design invariants:
- Python 3.10+ stdlib only; backed by existing BotDatabase SQLite tables.
- Original help entries are archived verbatim (raw ANSI + plain text + SHA-256)
  and are never overwritten or replaced by extracted summaries.
- Provenance tiers are strictly ranked and separated:
      verified_mechanic (5) > live_observation (4) > player_observation (3)
      > documented (2) > map_inferred (1)
- Conflicting facts across provenance tiers or sources are never silently
  discarded; both records remain persisted and an explicit row is written to
  `knowledge_contradictions`.
- Embedded ASCII/text map links are stored as `inferred_map_connection`
  (`provenance='map_inferred'`) and are only promoted to `confirmed_live_exit`
  (`provenance='verified_mechanic'`) when matched to a verified row in
  `room_exits`.
- Command capabilities are extracted strictly from captured help entries and
  real observed responses; capabilities are never invented.
"""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any, Callable, Optional

from dod_bot_pkg.config import KNOWN_CLASSES, KNOWN_RACES
from dod_bot_pkg.db import (
    BotDatabase,
    WORLD_INTEL_CATEGORIES,
    WORLD_INTEL_PROVENANCE_RANK,
)
from dod_bot_pkg.parser import strip_ansi

# ---------------------------------------------------------------------------
# Extraction regexes (grounded strictly in MUD help formatting)
# ---------------------------------------------------------------------------
_SYNTAX_RE = re.compile(
    r"^\s*(?:Syntax|Usage|Format|Command)\s*:\s*(.+?)\s*$", re.IGNORECASE
)
_ALIAS_RE = re.compile(
    r"^\s*(?:Alias(?:es)?|Short(?:cut)?s?|Also\s+known\s+as)\s*:\s*(.+?)\s*$",
    re.IGNORECASE,
)
_SEE_ALSO_RE = re.compile(
    r"^\s*(?:See\s+also|Related(?:\s+topics?)?)\s*:\s*(.+?)\s*$",
    re.IGNORECASE,
)
_MIN_LEVEL_RE = re.compile(
    r"\b(?:min(?:imum)?\s+level|level\s+req(?:uired|uirement)?|available\s+at\s+level|requires?\s+level)\s*[:=]?\s*(\d{1,3})\b",
    re.IGNORECASE,
)
_LEVEL_RANGE_RE = re.compile(
    r"\b(?:levels?|recommended(?:\s+levels?)?|level\s+range)\s*[:=]?\s*(\d{1,3})\s*(?:-|to)\s*(\d{1,3})\b",
    re.IGNORECASE,
)
_COST_RE = re.compile(
    r"\b(?:cost|costs|uses|drains|requires)\s*[:=]?\s*(\d{1,4})\s*(mana|blood(?:\s*points?)?|bp|move(?:ment|s)?|mv|hp|gold|coins?|qp|quest\s*points?)\b",
    re.IGNORECASE,
)
_COST_LABEL_RE = re.compile(
    r"^\s*(Mana|Blood|BP|Move(?:ment)?|Cost|Lag|Delay|Wait)\s*(?:cost)?\s*:\s*(.+?)\s*$",
    re.IGNORECASE,
)
_REQUIREMENT_RE = re.compile(
    r"^\s*(?:Requires?|Requirements?|Prereq(?:uisite)?s?)\s*:\s*(.+?)\s*$",
    re.IGNORECASE,
)
_RESTRICTION_RE = re.compile(
    r"^\s*(?:Restrictions?|Cannot\s+be\s+used|Not\s+allowed|Forbidden|Alignment|Align|Classes?\s+restricted)\s*:\s*(.+?)\s*$",
    re.IGNORECASE,
)
_PREREQ_INLINE_RE = re.compile(
    r"\b(?:prerequisite|prereq|requires\s+(?:skill|spell|knowledge\s+of))\s*[:=]?\s*['\"]?([a-z][a-z '\-]{1,32})['\"]?",
    re.IGNORECASE,
)
_AUTHOR_RE = re.compile(r"^\s*(?:Author|Builder|Creator)\s*:\s*(.+?)\s*$", re.IGNORECASE)
_LOCATION_RE = re.compile(
    r"^\s*(?:Location|Directions?|How\s+to\s+(?:reach|get\s+there)|Route|Entrance)\s*:\s*(.+?)\s*$",
    re.IGNORECASE,
)
_WEAR_SLOT_RE = re.compile(
    r"\b(?:wear(?:able|s)?\s+(?:on|slot|location)|slot|worn\s+on)\s*[:=]?\s*([a-z][a-z, /]{1,40})",
    re.IGNORECASE,
)
_ITEM_STAT_RE = re.compile(
    r"\b(hitroll|damroll|armor\s*class|ac|strength|str|dexterity|dex|intelligence|int|wisdom|wis|constitution|con|charisma|cha|luck|lck|hp|hitpoints?|mana|move(?:s)?|blood)\s*(?:by|:|=)?\s*([+-]?\d{1,4})\b",
    re.IGNORECASE,
)
_ITEM_FLAG_RE = re.compile(
    r"\b(magic|glow|hum|bless(?:ed)?|evil|anti-good|anti-evil|anti-neutral|nodrop|noremove|loyal|burnproof|two-handed|invis|metal|organic|artifact|quest(?:\s*item)?|nolocate|noselect|inventory)\b",
    re.IGNORECASE,
)
_DROP_RE = re.compile(
    r"\b(?:dropped\s+by|drops?\s+from|looted\s+from|carried\s+by)\s+([A-Z][A-Za-z0-9 '\-]{2,42})",
)
_MOB_DROPS_RE = re.compile(
    r"^\s*(?:Drops?|Loot|Treasure)\s*:\s*(.+?)\s*$",
    re.IGNORECASE,
)
_SOLD_BY_RE = re.compile(
    r"\b(?:sold\s+by|bought\s+from|purchased\s+from|vendor|shopkeeper|merchant)\s*[:=]?\s*([A-Z][A-Za-z0-9 '\-]{2,42})",
)
_SHOP_SELLS_RE = re.compile(
    r"^\s*(?:Sells?|Stock|Goods|Inventory|Services?)\s*:\s*(.+?)\s*$",
    re.IGNORECASE,
)
_QUEST_GIVER_RE = re.compile(
    r"^\s*(?:Quest\s*giver|Giver|NPC|Starts?\s+with)\s*:\s*(.+?)\s*$",
    re.IGNORECASE,
)
_QUEST_REWARD_RE = re.compile(
    r"^\s*(?:Rewards?|Prize|Payout)\s*:\s*(.+?)\s*$",
    re.IGNORECASE,
)
_IMMUNITY_RE = re.compile(
    r"\bimmune\s+to\s+([a-z][a-z, /'\-]{1,48})",
    re.IGNORECASE,
)
_RESIST_RE = re.compile(
    r"\bresistant\s+to\s+([a-z][a-z, /'\-]{1,48})",
    re.IGNORECASE,
)
_VULN_RE = re.compile(
    r"\b(?:vulnerable|weak|susceptible)\s+to\s+([a-z][a-z, /'\-]{1,48})",
    re.IGNORECASE,
)
_TRAVEL_KEYWORDS: tuple[str, ...] = (
    "portal",
    "recall",
    "word of recall",
    "ship",
    "boat",
    "ferry",
    "carriage",
    "wagon",
    "teleporter",
    "teleport",
    "gate",
    "summon",
    "astral walk",
    "nexus",
    "fly",
    "swim",
    "climb",
    "sail",
    "run",
    "myrlith",
    "speedwalk",
)
_ARG_TOKEN_RE = re.compile(r"(<[^>]+>|\[[^\]]+\])")
_RULE_HEADER_RE = re.compile(
    r"\b(?:rule(?:s)?|policy|punishment|illegal|prohibited|forbidden|harassment|multiplay(?:ing)?|botting|pkill|pk\s+rules?|law)\b",
    re.IGNORECASE,
)
_TRAVEL_LINE_RE = re.compile(
    r"\b(?:enter\s+(?:the\s+)?portal|cast\s+['\"]?(?:word of recall|gate|astral walk|nexus|teleport|summon)['\"]?|take\s+the\s+(?:ship|boat|ferry|carriage|road)|recall\s+to|travel\s+to|board\s+the\s+(?:ship|boat|ferry))\b",
    re.IGNORECASE,
)

# ASCII map detection helpers
_MAP_NODE_RE = re.compile(r"\[([^\]\r\n]{1,28})\]|\(([^()\r\n]{2,24})\)")
_MAP_HORIZ_CONN_RE = re.compile(r"(?:<[-=]+>|[-=]{2,}|[-=]+>|<[-=]+)")
_MAP_STRUCT_CHARS = frozenset("-|/+\\=<>[]()*")
_MAP_PURE_BORDER_RE = re.compile(r"^[\s\-=_*+#~]+$")

_DIR_OPPOSITES: dict[str, str] = {
    "north": "south",
    "south": "north",
    "east": "west",
    "west": "east",
    "northeast": "southwest",
    "northwest": "southeast",
    "southeast": "northwest",
    "southwest": "northeast",
    "up": "down",
    "down": "up",
}

_KNOWN_CLASSES_LOWER = {c.lower(): c for c in KNOWN_CLASSES}
_KNOWN_RACES_LOWER = {r.lower(): r for r in KNOWN_RACES}

_REFUSAL_MARKERS: tuple[str, ...] = (
    "no help on",
    "no help found",
    "no such help",
    "sorry, no help",
    "immortal only",
    "for immortals only",
    "that is an immortal",
    "you aren't high enough level",
    "you are not high enough level",
    "permission denied",
    "huh?",
)


def _is_refusal_text(plain_text: str) -> bool:
    low = strip_ansi(plain_text or "").strip().lower()
    if not low:
        return True
    # Avoid false-positives on long rich help docs mentioning e.g. "you cannot cast while sleeping"
    if len(low) > 220:
        return False
    return any(tok in low for tok in _REFUSAL_MARKERS)


def _clean_list_field(raw: str) -> list[str]:
    parts = re.split(r"[,;/]+|\band\b", raw)
    out: list[str] = []
    seen: set[str] = set()
    for part in parts:
        cleaned = part.strip(" .:'\"()[]")
        if not cleaned or len(cleaned) > 48:
            continue
        key = cleaned.lower()
        if key not in seen:
            seen.add(key)
            out.append(cleaned)
    return out


def _norm_key(category: str, name: str) -> str:
    slug = re.sub(r"\s+", "_", name.strip().lower())
    return f"{category.strip().lower()}:{slug}"


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()


def _is_ascii_map_line(line: str) -> bool:
    stripped = line.rstrip()
    if len(stripped.strip()) < 3:
        return False
    if _MAP_PURE_BORDER_RE.match(stripped):
        return False
    # Reject tabular key: value prose lines
    if ":" in stripped and "[" not in stripped and "--" not in stripped and "|" not in stripped:
        return False
    has_horiz = bool(_MAP_HORIZ_CONN_RE.search(stripped))
    has_nodes = bool(_MAP_NODE_RE.search(stripped))
    has_vert = bool(re.search(r"(?:^|\s)[|/\\](?:\s|$)", stripped))
    has_cross = "+" in stripped and ("-" in stripped or "|" in stripped)
    has_compass = bool(re.search(r"\bN\b.*\bS\b|\bW\s*[-+]+\s*E\b", stripped))
    if has_nodes and (has_horiz or has_vert or has_cross or len(_MAP_NODE_RE.findall(stripped)) >= 2):
        return True
    if has_cross:
        return True
    if has_vert and stripped.strip().replace("|", "").replace("/", "").replace("\\", "").replace("+", "").replace("^", "").replace("v", "").replace(" ", "") == "":
        return True
    if has_horiz and stripped.count("-") + stripped.count("=") >= 3 and len(stripped.split()) <= 6:
        return True
    if has_compass:
        return True
    # High density of structural drawing characters without normal prose punctuation
    non_space = [ch for ch in stripped if not ch.isspace()]
    if non_space:
        ratio = sum(1 for ch in non_space if ch in _MAP_STRUCT_CHARS) / len(non_space)
        if ratio >= 0.45 and len(non_space) >= 4 and "." not in stripped:
            return True
    return False


def _extract_line_nodes(line: str) -> list[dict[str, Any]]:
    nodes: list[dict[str, Any]] = []
    for m in _MAP_NODE_RE.finditer(line):
        label = (m.group(1) if m.group(1) is not None else m.group(2) or "").strip()
        if not label or label.lower() in {"n", "s", "e", "w", "ne", "nw", "se", "sw"}:
            continue
        nodes.append(
            {
                "label": label,
                "start": m.start(),
                "end": m.end(),
                "center": (m.start() + m.end()) / 2.0,
            }
        )
    if nodes:
        return nodes
    # Fallback: plain capitalized labels joined by horizontal dashes like "Town --- Forest"
    if _MAP_HORIZ_CONN_RE.search(line):
        pos = 0
        for chunk in _MAP_HORIZ_CONN_RE.split(line):
            idx = line.find(chunk, pos)
            pos = idx + len(chunk)
            label = chunk.strip(" |+<>[]()")
            if label and re.search(r"[A-Za-z]{2,}", label) and len(label) <= 28:
                nodes.append(
                    {
                        "label": label,
                        "start": idx,
                        "end": idx + len(chunk),
                        "center": idx + len(chunk) / 2.0,
                    }
                )
    return nodes


def _parse_ascii_map_graph(plain_lines: list[str]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Parse text labels/nodes and inferred spatial edges from an ASCII map block."""
    row_nodes: dict[int, list[dict[str, Any]]] = {}
    all_nodes: list[dict[str, Any]] = []
    seen_labels: set[str] = set()
    edges: list[dict[str, Any]] = []
    seen_edges: set[tuple[str, str, str]] = set()

    def add_edge(src: str, dst: str, direction: str, symbol: str) -> None:
        if not src or not dst or src.lower() == dst.lower():
            return
        key = (src.lower(), dst.lower(), direction)
        if key not in seen_edges:
            seen_edges.add(key)
            edges.append(
                {
                    "from_label": src,
                    "to_label": dst,
                    "direction": direction,
                    "connector_symbol": symbol,
                    "connection_status": "inferred_map_connection",
                    "provenance": "map_inferred",
                    "confidence": 0.45,
                }
            )
        opp = _DIR_OPPOSITES.get(direction)
        if opp and ">" not in symbol and "<" not in symbol:
            rkey = (dst.lower(), src.lower(), opp)
            if rkey not in seen_edges:
                seen_edges.add(rkey)
                edges.append(
                    {
                        "from_label": dst,
                        "to_label": src,
                        "direction": opp,
                        "connector_symbol": symbol,
                        "connection_status": "inferred_map_connection",
                        "provenance": "map_inferred",
                        "confidence": 0.45,
                    }
                )

    for r_idx, line in enumerate(plain_lines):
        nodes = _extract_line_nodes(line)
        if not nodes:
            continue
        row_nodes[r_idx] = nodes
        for n in nodes:
            n["row"] = r_idx
            lk = n["label"].lower()
            if lk not in seen_labels:
                seen_labels.add(lk)
                all_nodes.append(
                    {"label": n["label"], "row": r_idx, "col": n["start"]}
                )
        # Same-row east/west horizontal connectors
        for left, right in zip(nodes, nodes[1:]):
            between = line[left["end"] : right["start"]].strip()
            if between and set(between.replace(" ", "")) <= set("-=<>+"):
                if ">" in between and "<" not in between:
                    add_edge(left["label"], right["label"], "east", between)
                elif "<" in between and ">" not in between:
                    add_edge(right["label"], left["label"], "west", between)
                else:
                    add_edge(left["label"], right["label"], "east", between)

    # Vertical and diagonal connectors across 1..3 intervening connector rows
    sorted_rows = sorted(row_nodes.keys())
    for idx_a, r_a in enumerate(sorted_rows):
        for r_b in sorted_rows[idx_a + 1 :]:
            gap = r_b - r_a
            if gap > 4:
                break
            mid_lines = plain_lines[r_a + 1 : r_b]
            for na in row_nodes[r_a]:
                for nb in row_nodes[r_b]:
                    dx = nb["center"] - na["center"]
                    # Strictly check for connector symbols along the interpolated column path
                    found_symbols: list[str] = []
                    for step_i, mid in enumerate(mid_lines, start=1):
                        frac = step_i / float(gap)
                        col_est = int(round(na["center"] + dx * frac))
                        lo = max(0, col_est - 2)
                        hi = min(len(mid), col_est + 3)
                        window = mid[lo:hi]
                        for ch in ("|", "/", "\\", "+", "^", "v"):
                            if ch in window:
                                found_symbols.append(ch)
                                break
                    if not mid_lines or len(found_symbols) < max(1, len(mid_lines)):
                        continue
                    sym_str = "".join(found_symbols)
                    if abs(dx) <= 4.0 and ("|" in sym_str or "+" in sym_str or "^" in sym_str or "v" in sym_str):
                        add_edge(na["label"], nb["label"], "south", sym_str)
                    elif dx > 4.0 and ("\\" in sym_str or "+" in sym_str):
                        add_edge(na["label"], nb["label"], "southeast", sym_str)
                    elif dx < -4.0 and ("/" in sym_str or "+" in sym_str):
                        add_edge(na["label"], nb["label"], "southwest", sym_str)

    return all_nodes, edges


class WorldIntelligenceEngine:
    """Extracts, archives, cross-references, reconciles, and serves world knowledge."""

    def __init__(
        self,
        db: BotDatabase,
        *,
        wall_clock: Optional[Callable[[], float]] = None,
    ) -> None:
        self.db = db
        self._wall_clock = wall_clock

    # ------------------------------------------------------------------
    # 1. Verbatim archival & integrity verification
    # ------------------------------------------------------------------
    def archive_verbatim_help_entry(
        self,
        primary_keyword: str,
        body_raw_ansi: str,
        body_plain: str,
        *,
        captured_by_char: Optional[str] = None,
        source_command: str = "",
    ) -> str:
        """Persist an immutable verbatim copy of a help entry and return its SHA-256."""
        return self.db.archive_help_entry_verbatim(
            primary_keyword=primary_keyword.strip().upper(),
            body_raw_ansi=body_raw_ansi,
            body_plain=body_plain,
            captured_by_char=captured_by_char,
            source_command=source_command,
        )

    def verify_help_archive_integrity(self) -> dict[str, Any]:
        return self.db.verify_help_archive_integrity()

    # ------------------------------------------------------------------
    # 2. Embedded ASCII / text map extraction & live-exit reconciliation
    # ------------------------------------------------------------------
    def extract_ascii_maps(
        self,
        source_topic: str,
        raw_ansi: str,
        plain_text: str,
        *,
        area_hint: Optional[str] = None,
        source_sha256: Optional[str] = None,
    ) -> list[dict[str, Any]]:
        """Detect embedded ASCII/text maps, preserve exact originals, and persist
        parsed edges strictly as `inferred_map_connection` (`provenance='map_inferred'`)."""
        plain_lines = plain_text.splitlines()
        raw_lines = raw_ansi.splitlines()
        if len(raw_lines) != len(plain_lines):
            raw_lines = list(plain_lines)
        doc_sha = source_sha256 or _sha256_text(plain_text)

        blocks: list[tuple[int, int]] = []
        start: Optional[int] = None
        for i, line in enumerate(plain_lines):
            if _is_ascii_map_line(line):
                if start is None:
                    start = i
            else:
                if start is not None:
                    if i - start >= 3:
                        blocks.append((start, i))
                    start = None
        if start is not None and len(plain_lines) - start >= 3:
            blocks.append((start, len(plain_lines)))

        known_areas = self._load_area_names()
        resolved_area = area_hint or self._match_area_name(source_topic, plain_text, known_areas)
        extracted: list[dict[str, Any]] = []

        for b_idx, (s_i, e_i) in enumerate(blocks):
            blk_plain_lines = plain_lines[s_i:e_i]
            blk_raw_lines = raw_lines[s_i:e_i]
            nodes, edges = _parse_ascii_map_graph(blk_plain_lines)
            if len(nodes) < 2 and len(edges) < 1:
                continue
            blk_plain = "\n".join(blk_plain_lines)
            blk_raw = "\n".join(blk_raw_lines)
            map_id = f"{source_topic.strip().upper()}#map{b_idx}:{_sha256_text(blk_plain)[:10]}"
            title = ""
            if s_i > 0 and plain_lines[s_i - 1].strip() and len(plain_lines[s_i - 1].strip()) <= 64:
                title = plain_lines[s_i - 1].strip(" :-=")
            if not title:
                title = f"{source_topic.strip().title()} Map"

            associated_vnums = self._match_room_vnums_for_map(nodes, resolved_area)
            self.db.upsert_ascii_map(
                map_id=map_id,
                source_topic=source_topic.strip().upper(),
                source_sha256=doc_sha,
                raw_map_ansi=blk_raw,
                raw_map_plain=blk_plain,
                area_name=resolved_area,
                title=title,
                nodes=nodes,
                edges=edges,
                associated_room_vnums=associated_vnums,
                provenance="documented",
                confidence=0.75,
            )
            for edge in edges:
                from_vnum = self._lookup_room_vnum(edge["from_label"], resolved_area)
                to_vnum = self._lookup_room_vnum(edge["to_label"], resolved_area)
                self.db.upsert_ascii_map_connection(
                    map_id=map_id,
                    from_label=edge["from_label"],
                    to_label=edge["to_label"],
                    direction=edge["direction"],
                    connector_symbol=edge["connector_symbol"],
                    from_area=resolved_area,
                    to_area=resolved_area,
                    from_room_vnum=from_vnum,
                    to_room_vnum=to_vnum,
                    connection_status="inferred_map_connection",
                    provenance="map_inferred",
                    confidence=0.45,
                )
                self.db.upsert_world_relationship(
                    src_type="map_node",
                    src_name=edge["from_label"],
                    relation=f"map_{edge['direction']}",
                    dst_type="map_node",
                    dst_name=edge["to_label"],
                    conditions={"map_id": map_id, "status": "inferred_map_connection", "area": resolved_area},
                    source_topic=source_topic.strip().upper(),
                    provenance="map_inferred",
                    confidence=0.45,
                )
            if resolved_area:
                self.db.upsert_world_relationship(
                    src_type="map",
                    src_name=map_id,
                    relation="depicts_area",
                    dst_type="area",
                    dst_name=resolved_area,
                    conditions={"title": title, "associated_room_vnums": associated_vnums},
                    source_topic=source_topic.strip().upper(),
                    provenance="documented",
                    confidence=0.75,
                )
            self._record_entry(
                category="map",
                name=title if b_idx == 0 else f"{title} ({b_idx + 1})",
                source_topic=source_topic,
                source_sha256=doc_sha,
                summary=f"Embedded ASCII map from {source_topic} ({len(nodes)} nodes, {len(edges)} inferred edges)",
                structured={
                    "map_id": map_id,
                    "area_name": resolved_area,
                    "node_labels": [n["label"] for n in nodes],
                    "inferred_edge_count": len(edges),
                    "associated_room_vnums": associated_vnums,
                },
                provenance="documented",
                confidence=0.75,
            )
            extracted.append(
                {
                    "map_id": map_id,
                    "title": title,
                    "area_name": resolved_area,
                    "nodes": nodes,
                    "edges": edges,
                    "associated_room_vnums": associated_vnums,
                }
            )
        return extracted

    def reconcile_maps_with_live_rooms(self) -> dict[str, int]:
        """Associate stored ASCII maps with discovered room vnums and promote inferred
        map connections to `confirmed_live_exit` ONLY when backed by a verified `room_exits` row."""
        maps = self.db.get_ascii_maps(limit=1000)
        rooms = self.db.conn.execute(
            "SELECT room_key, vnum, title, area FROM rooms"
        ).fetchall()
        if not maps or not rooms:
            return {"maps_updated": 0, "rooms_linked": 0, "exits_confirmed": 0}

        verified_exits = self.db.conn.execute(
            """
            SELECT r1.vnum AS from_vnum, r1.title AS from_title, r1.area AS from_area,
                   LOWER(re.direction) AS direction,
                   COALESCE(r2.vnum, re.to_vnum) AS to_vnum,
                   r2.title AS to_title, r2.area AS to_area
            FROM room_exits re
            JOIN rooms r1 ON r1.room_key = re.from_room_key
            LEFT JOIN rooms r2 ON r2.room_key = re.to_room_key
            WHERE re.verified = 1
            """
        ).fetchall()

        dir_aliases = {
            "n": "north", "s": "south", "e": "east", "w": "west",
            "ne": "northeast", "nw": "northwest", "se": "southeast", "sw": "southwest",
            "u": "up", "d": "down",
        }
        verified_pairs: set[tuple[int, str, int]] = set()
        for vx in verified_exits:
            if vx["from_vnum"] is None or vx["to_vnum"] is None:
                continue
            d = dir_aliases.get(str(vx["direction"]).lower(), str(vx["direction"]).lower())
            verified_pairs.add((int(vx["from_vnum"]), d, int(vx["to_vnum"])))

        maps_updated = 0
        rooms_linked = 0
        exits_confirmed = 0
        for mp in maps:
            nodes = mp.get("nodes") or []
            area_name = mp.get("area_name")
            existing_vnums = set(int(v) for v in (mp.get("associated_room_vnums") or []) if v is not None)
            matched_vnums = set(self._match_room_vnums_for_map(nodes, area_name))
            merged = sorted(existing_vnums | matched_vnums)
            if merged != sorted(existing_vnums):
                self.db.upsert_ascii_map(
                    map_id=mp["map_id"],
                    source_topic=mp["source_topic"],
                    source_sha256=mp["source_sha256"],
                    raw_map_ansi=mp["raw_map_ansi"],
                    raw_map_plain=mp["raw_map_plain"],
                    area_name=area_name,
                    title=mp["title"],
                    nodes=nodes,
                    edges=mp.get("edges") or [],
                    associated_room_vnums=merged,
                    provenance=mp.get("provenance", "documented"),
                    confidence=float(mp.get("confidence", 0.75)),
                )
                maps_updated += 1
                rooms_linked += len(matched_vnums - existing_vnums)

            conns = self.db.get_ascii_map_connections(map_id=mp["map_id"], limit=1000)
            for c in conns:
                fv = c.get("from_room_vnum") or self._lookup_room_vnum(c["from_label"], area_name)
                tv = c.get("to_room_vnum") or self._lookup_room_vnum(c["to_label"], area_name)
                d = dir_aliases.get(str(c["direction"]).lower(), str(c["direction"]).lower())
                if fv is not None and tv is not None and (int(fv), d, int(tv)) in verified_pairs:
                    if c.get("connection_status") != "confirmed_live_exit":
                        exits_confirmed += 1
                    self.db.upsert_ascii_map_connection(
                        map_id=mp["map_id"],
                        from_label=c["from_label"],
                        to_label=c["to_label"],
                        direction=d,
                        connector_symbol=c.get("connector_symbol", ""),
                        from_area=c.get("from_area") or area_name,
                        to_area=c.get("to_area") or area_name,
                        from_room_vnum=int(fv),
                        to_room_vnum=int(tv),
                        connection_status="confirmed_live_exit",
                        provenance="verified_mechanic",
                        confidence=1.0,
                    )
                    self.db.upsert_world_relationship(
                        src_type="map_node",
                        src_name=c["from_label"],
                        relation=f"map_{d}",
                        dst_type="map_node",
                        dst_name=c["to_label"],
                        conditions={
                            "map_id": mp["map_id"],
                            "status": "confirmed_live_exit",
                            "from_room_vnum": int(fv),
                            "to_room_vnum": int(tv),
                        },
                        source_topic=mp["source_topic"],
                        provenance="verified_mechanic",
                        confidence=1.0,
                    )
                elif fv != c.get("from_room_vnum") or tv != c.get("to_room_vnum"):
                    self.db.upsert_ascii_map_connection(
                        map_id=mp["map_id"],
                        from_label=c["from_label"],
                        to_label=c["to_label"],
                        direction=d,
                        connector_symbol=c.get("connector_symbol", ""),
                        from_area=c.get("from_area") or area_name,
                        to_area=c.get("to_area") or area_name,
                        from_room_vnum=fv,
                        to_room_vnum=tv,
                        connection_status=c.get("connection_status", "inferred_map_connection"),
                        provenance=c.get("provenance", "map_inferred"),
                        confidence=float(c.get("confidence", 0.45)),
                    )
        return {
            "maps_updated": maps_updated,
            "rooms_linked": rooms_linked,
            "exits_confirmed": exits_confirmed,
        }

    # ------------------------------------------------------------------
    # 3. Exhaustive structured extraction from verbatim help entries
    # ------------------------------------------------------------------
    def extract_help_entry(self, primary_keyword: str) -> dict[str, Any]:
        """Extract all supported structured knowledge categories, command capability
        details, embedded ASCII maps, and entity relationships from one verbatim help
        entry. Never modifies `help_topics` or `help_entry_archive`."""
        kw = primary_keyword.strip().upper()
        row = self.db.conn.execute(
            """
            SELECT primary_keyword, min_level, aliases_json, keywords_raw, body_raw_ansi, body_plain
            FROM help_topics
            WHERE UPPER(primary_keyword) = ?
            """,
            (kw,),
        ).fetchone()
        if not row or not row["body_plain"]:
            return {"keyword": kw, "indexed": False, "reason": "no_body"}

        raw_ansi = row["body_raw_ansi"] if row["body_raw_ansi"] is not None else row["body_plain"]
        plain = row["body_plain"]
        if _is_refusal_text(plain):
            return {"keyword": kw, "indexed": False, "reason": "refusal_or_empty"}

        doc_sha = self.archive_verbatim_help_entry(
            kw, raw_ansi, plain, source_command=f"help {kw.lower()}"
        )
        lines = plain.splitlines()
        plain_low = plain.lower()
        kw_low = kw.lower()
        try:
            aliases = [str(a).strip() for a in json.loads(row["aliases_json"] or "[]") if str(a).strip()]
        except Exception:
            aliases = [kw]

        first_summary = ""
        for ln in lines:
            st = ln.strip()
            if st and not _MAP_PURE_BORDER_RE.match(st) and not _is_ascii_map_line(ln):
                first_summary = st[:240]
                break

        # Extract common structured fields
        syntaxes: list[str] = []
        arguments: list[str] = []
        doc_aliases: list[str] = list(aliases)
        see_also: list[str] = []
        requirements: list[str] = []
        restrictions: list[str] = []
        costs: dict[str, str] = {}
        author: Optional[str] = None
        location_hints: list[str] = []
        quest_givers: list[str] = []
        quest_rewards: list[str] = []
        mob_drops: list[str] = []
        shop_goods: list[str] = []

        for ln in lines:
            st = ln.strip()
            if not st:
                continue
            m = _SYNTAX_RE.match(st)
            if m:
                syn = m.group(1).strip()
                if syn and syn not in syntaxes:
                    syntaxes.append(syn)
                    for tok in _ARG_TOKEN_RE.findall(syn):
                        if tok not in arguments:
                            arguments.append(tok)
                continue
            m = _ALIAS_RE.match(st)
            if m:
                for a in _clean_list_field(m.group(1)):
                    if a.lower() not in {x.lower() for x in doc_aliases}:
                        doc_aliases.append(a)
                continue
            m = _SEE_ALSO_RE.match(st)
            if m:
                see_also.extend(_clean_list_field(m.group(1)))
                continue
            m = _REQUIREMENT_RE.match(st)
            if m:
                requirements.extend(_clean_list_field(m.group(1)))
                continue
            m = _RESTRICTION_RE.match(st)
            if m:
                restrictions.append(st)
                continue
            m = _COST_LABEL_RE.match(st)
            if m:
                costs[m.group(1).lower()] = m.group(2).strip()
                continue
            m = _AUTHOR_RE.match(st)
            if m and not author:
                author = m.group(1).strip()
                continue
            m = _LOCATION_RE.match(st)
            if m:
                location_hints.append(m.group(1).strip())
                continue
            m = _QUEST_GIVER_RE.match(st)
            if m:
                quest_givers.extend(_clean_list_field(m.group(1)))
                continue
            m = _QUEST_REWARD_RE.match(st)
            if m:
                quest_rewards.append(m.group(1).strip())
                continue
            m = _MOB_DROPS_RE.match(st)
            if m:
                mob_drops.extend(_clean_list_field(m.group(1)))
                continue
            m = _SHOP_SELLS_RE.match(st)
            if m:
                shop_goods.extend(_clean_list_field(m.group(1)))
                continue

        for m in _COST_RE.finditer(plain):
            unit = m.group(2).lower().replace(" ", "_")
            costs.setdefault(unit, f"{m.group(1)} {m.group(2)}")

        min_level = int(row["min_level"] or 0)
        m_min = _MIN_LEVEL_RE.search(plain)
        if m_min:
            min_level = max(min_level, int(m_min.group(1)))

        level_range: Optional[tuple[int, int]] = None
        m_rng = _LEVEL_RANGE_RE.search(plain)
        if m_rng:
            level_range = (int(m_rng.group(1)), int(m_rng.group(2)))

        prereqs: list[str] = []
        for m in _PREREQ_INLINE_RE.finditer(plain):
            val = m.group(1).strip(" .:'\"")
            if val and val.lower() != kw_low and val.lower() not in {p.lower() for p in prereqs}:
                prereqs.append(val)

        mentioned_classes = [
            canon for low_c, canon in _KNOWN_CLASSES_LOWER.items()
            if re.search(rf"\b{re.escape(low_c)}s?\b", plain_low)
        ]
        mentioned_races = [
            canon for low_r, canon in _KNOWN_RACES_LOWER.items()
            if re.search(rf"\b{re.escape(low_r)}s?\b", plain_low)
        ]
        immunities = [x for m in _IMMUNITY_RE.finditer(plain) for x in _clean_list_field(m.group(1))]
        resistances = [x for m in _RESIST_RE.finditer(plain) for x in _clean_list_field(m.group(1))]
        vulnerabilities = [x for m in _VULN_RE.finditer(plain) for x in _clean_list_field(m.group(1))]

        item_stats: dict[str, int] = {}
        for m in _ITEM_STAT_RE.finditer(plain):
            stat_name = m.group(1).lower().replace(" ", "_")
            try:
                item_stats[stat_name] = int(m.group(2))
            except ValueError:
                pass
        item_flags = sorted({m.group(1).lower() for m in _ITEM_FLAG_RE.finditer(plain)})
        wear_slots: list[str] = []
        for m in _WEAR_SLOT_RE.finditer(plain):
            wear_slots.extend(_clean_list_field(m.group(1)))
        dropped_by = [m.group(1).strip(" .:'\"") for m in _DROP_RE.finditer(plain)]
        sold_by = [m.group(1).strip(" .:'\"") for m in _SOLD_BY_RE.finditer(plain)]
        travel_methods_found = [
            tm for tm in _TRAVEL_KEYWORDS if re.search(rf"\b{re.escape(tm)}\b", plain_low)
        ]
        travel_instructions = [
            ln.strip() for ln in lines if _TRAVEL_LINE_RE.search(ln)
        ]

        # Classify strictly from cross-tables and explicit document cues
        categories_written: set[str] = set()
        is_registered_cmd = self.db.conn.execute(
            "SELECT 1 FROM command_registry WHERE LOWER(command_name) = ? OR LOWER(help_keyword) = ?",
            (kw_low, kw_low),
        ).fetchone() is not None
        skill_rows = self.db.conn.execute(
            "SELECT class, type, level, name, adept_pct FROM skills WHERE LOWER(name) = ?",
            (kw_low,),
        ).fetchall()
        is_known_area = self.db.conn.execute(
            "SELECT name FROM areas WHERE LOWER(name) = ?", (kw_low,)
        ).fetchone() is not None

        has_cast_syntax = any(s.lower().startswith(("cast ", "c '", "c \"")) for s in syntaxes)
        is_spell = any(str(r["type"]).lower() == "spell" for r in skill_rows) or has_cast_syntax or bool(
            re.search(r"\b(?:this\s+spell|spell\s+level|casts?\s+this|mana\s+cost)\b", plain_low)
        )
        is_skill = (
            any(str(r["type"]).lower() in {"skill", "tongue", "weapon"} for r in skill_rows)
            or bool(re.search(r"\b(?:this\s+skill|passive\s+skill|active\s+skill|practice\s+this\s+skill|combat\s+skill)\b", plain_low))
        )
        is_class = kw_low in _KNOWN_CLASSES_LOWER or bool(
            re.search(r"\b(?:is\s+a\s+(?:playable\s+)?class|primary\s+stat|prime\s+attribute)\b", plain_low)
        )
        is_race = kw_low in _KNOWN_RACES_LOWER or bool(
            re.search(r"\b(?:is\s+a\s+(?:playable\s+)?race|racial\s+(?:ability|abilities|bonus|resist|stat))\b", plain_low)
        )
        is_command = is_registered_cmd or (bool(syntaxes) and not is_spell and not is_skill)
        is_area = is_known_area or bool(author) or bool(
            level_range and (location_hints or re.search(r"\b(?:area|zone|region|city|town|dungeon|forest|valley|island|castle|tower|keep|plains|swamp|cavern)\b", plain_low))
        )
        is_quest = bool(quest_givers or quest_rewards) or bool(
            "quest" in kw_low or re.search(r"\b(?:quest\s+objective|complete\s+this\s+quest|quest\s+master|quest\s+line)\b", plain_low)
        )
        is_shop = bool(shop_goods or sold_by) or bool(
            re.search(r"\b(?:shopkeeper|general\s+store|armory|weapon\s+shop|magic\s+shop|merchant|buy\s+and\s+sell|appraise)\b", plain_low)
        )
        is_item = bool(wear_slots or (item_stats and (item_flags or dropped_by or sold_by))) or bool(
            re.search(r"\b(?:artifact|weapon\s+damage|damage\s+dice|item\s+flags|worn\s+on|this\s+item|this\s+potion|this\s+scroll)\b", plain_low)
        )
        is_mob = bool(mob_drops or immunities or vulnerabilities or resistances) and not is_spell and not is_race and not is_class
        if not is_mob and re.search(r"\b(?:this\s+mob|this\s+monster|boss\s+mob|aggressive\s+mob|guards?\s+the|inhabits?\s+the|spawns?\s+in)\b", plain_low):
            is_mob = True
        is_rule = bool(_RULE_HEADER_RE.search(kw_low)) or len(_RULE_HEADER_RE.findall(plain_low)) >= 2
        is_travel = bool(travel_instructions) or bool(
            any(k in kw_low for k in ("portal", "recall", "travel", "ship", "boat", "ferry", "gate", "teleport", "nexus", "speedwalk"))
        )

        # 1) Syntax records
        for syn in syntaxes:
            self._record_entry(
                category="syntax",
                name=f"{kw} :: {syn}",
                source_topic=kw,
                source_sha256=doc_sha,
                summary=syn,
                structured={"topic": kw, "syntax": syn, "arguments": _ARG_TOKEN_RE.findall(syn)},
            )
            categories_written.add("syntax")

        # 2) Command & capability catalogue (strictly grounded; never invent unregistered fake commands)
        if is_command or is_registered_cmd:
            cmd_key = kw.lower()
            cmd_struct = {
                "command": cmd_key,
                "syntax": syntaxes,
                "arguments": arguments,
                "min_level": min_level,
                "requirements": requirements,
                "restrictions": restrictions,
                "aliases": doc_aliases,
                "costs": costs,
            }
            self._record_entry(
                category="command",
                name=cmd_key,
                source_topic=kw,
                source_sha256=doc_sha,
                summary=syntaxes[0] if syntaxes else first_summary,
                structured=cmd_struct,
            )
            categories_written.add("command")
            existing_cap = self.db.get_command_capability(cmd_key)
            known_resp = existing_cap["known_responses"] if existing_cap else []
            self.db.upsert_command_capability(
                command_name=cmd_key,
                syntax=syntaxes,
                arguments=arguments,
                requirements=(requirements + ([f"min_level:{min_level}"] if min_level > 0 else [])),
                restrictions=restrictions,
                aliases=doc_aliases,
                known_responses=known_resp,
                help_keyword=kw,
                help_sha256=doc_sha,
                provenance="documented",
                confidence=0.85 if is_registered_cmd else 0.75,
                verified_live=bool(existing_cap and existing_cap.get("verified_live")),
            )

        # 3) Class
        if is_class:
            cls_name = _KNOWN_CLASSES_LOWER.get(kw_low, kw.title())
            self._record_entry(
                category="class",
                name=cls_name,
                source_topic=kw,
                source_sha256=doc_sha,
                summary=first_summary,
                structured={
                    "class_name": cls_name,
                    "mentioned_races": mentioned_races,
                    "restrictions": restrictions,
                    "requirements": requirements,
                },
            )
            categories_written.add("class")
            for race in mentioned_races:
                self.db.upsert_world_relationship(
                    "class", cls_name, "associated_race", "race", race,
                    source_topic=kw, provenance="documented", confidence=0.70,
                )

        # 4) Race
        if is_race:
            race_name = _KNOWN_RACES_LOWER.get(kw_low, kw.title())
            self._record_entry(
                category="race",
                name=race_name,
                source_topic=kw,
                source_sha256=doc_sha,
                summary=first_summary,
                structured={
                    "race_name": race_name,
                    "mentioned_classes": mentioned_classes,
                    "immunities": immunities,
                    "resistances": resistances,
                    "vulnerabilities": vulnerabilities,
                    "restrictions": restrictions,
                },
            )
            categories_written.add("race")
            for cls in mentioned_classes:
                self.db.upsert_world_relationship(
                    "race", race_name, "associated_class", "class", cls,
                    source_topic=kw, provenance="documented", confidence=0.70,
                )

        # 5) Spell & 6) Skill
        if is_spell or is_skill:
            cat = "spell" if is_spell else "skill"
            ability_name = kw.title()
            class_levels = {str(r["class"]): int(r["level"]) for r in skill_rows}
            for cls in mentioned_classes:
                class_levels.setdefault(cls, min_level)
            self._record_entry(
                category=cat,
                name=ability_name,
                source_topic=kw,
                source_sha256=doc_sha,
                summary=first_summary,
                structured={
                    "name": ability_name,
                    "type": cat,
                    "syntax": syntaxes,
                    "arguments": arguments,
                    "min_level": min_level,
                    "class_levels": class_levels,
                    "costs": costs,
                    "prerequisites": prereqs + requirements,
                    "restrictions": restrictions,
                },
            )
            categories_written.add(cat)
            for cls, req_lvl in class_levels.items():
                self.db.upsert_world_relationship(
                    "class", cls, f"grants_{cat}", cat, ability_name,
                    conditions={"min_level": req_lvl},
                    source_topic=kw, provenance="documented", confidence=0.80,
                )
            for pre in prereqs:
                self.db.upsert_world_relationship(
                    cat, ability_name, "requires_prerequisite", "ability", pre.title(),
                    source_topic=kw, provenance="documented", confidence=0.75,
                )
            if syntaxes:
                existing_cap = self.db.get_command_capability(kw_low)
                self.db.upsert_command_capability(
                    command_name=kw_low,
                    syntax=syntaxes,
                    arguments=arguments,
                    requirements=prereqs + requirements,
                    restrictions=restrictions,
                    aliases=doc_aliases,
                    known_responses=existing_cap["known_responses"] if existing_cap else [],
                    help_keyword=kw,
                    help_sha256=doc_sha,
                    provenance="documented",
                    confidence=0.75,
                    verified_live=bool(existing_cap and existing_cap.get("verified_live")),
                )

        # 7) Area
        area_name_resolved: Optional[str] = None
        if is_area:
            area_name_resolved = kw.title()
            self._record_entry(
                category="area",
                name=area_name_resolved,
                source_topic=kw,
                source_sha256=doc_sha,
                summary=first_summary,
                structured={
                    "area_name": area_name_resolved,
                    "author": author,
                    "min_level": level_range[0] if level_range else min_level,
                    "max_level": level_range[1] if level_range else None,
                    "directions": location_hints,
                    "travel_methods": travel_methods_found,
                    "restrictions": restrictions,
                },
            )
            categories_written.add("area")
            for tm in travel_methods_found:
                self.db.upsert_world_relationship(
                    "area", area_name_resolved, "reachable_via", "travel_method", tm,
                    conditions={"directions": location_hints[:3]},
                    source_topic=kw, provenance="documented", confidence=0.70,
                )

        # 8) Quest
        if is_quest:
            quest_name = kw.title()
            self._record_entry(
                category="quest",
                name=quest_name,
                source_topic=kw,
                source_sha256=doc_sha,
                summary=first_summary,
                structured={
                    "quest_name": quest_name,
                    "min_level": level_range[0] if level_range else min_level,
                    "max_level": level_range[1] if level_range else None,
                    "givers": quest_givers,
                    "rewards": quest_rewards,
                    "prerequisites": prereqs + requirements,
                    "restrictions": restrictions,
                    "locations": location_hints,
                    "travel_methods": travel_methods_found,
                },
            )
            categories_written.add("quest")
            for g in quest_givers:
                self.db.upsert_world_relationship(
                    "quest", quest_name, "given_by", "mob", g,
                    source_topic=kw, provenance="documented", confidence=0.75,
                )
            for pre in prereqs:
                self.db.upsert_world_relationship(
                    "quest", quest_name, "requires_prerequisite", "quest", pre.title(),
                    source_topic=kw, provenance="documented", confidence=0.70,
                )
            if area_name_resolved:
                self.db.upsert_world_relationship(
                    "quest", quest_name, "located_in", "area", area_name_resolved,
                    source_topic=kw, provenance="documented", confidence=0.75,
                )

        # 9) Mob
        if is_mob:
            mob_name = kw.title()
            self._record_entry(
                category="mob",
                name=mob_name,
                source_topic=kw,
                source_sha256=doc_sha,
                summary=first_summary,
                structured={
                    "mob_name": mob_name,
                    "level_range": list(level_range) if level_range else None,
                    "min_level": min_level,
                    "immunities": immunities,
                    "resistances": resistances,
                    "vulnerabilities": vulnerabilities,
                    "drops": mob_drops,
                    "locations": location_hints,
                },
            )
            categories_written.add("mob")
            for imm in immunities:
                self.db.upsert_world_relationship(
                    "mob", mob_name, "immune_to", "damage_or_effect", imm.lower(),
                    source_topic=kw, provenance="documented", confidence=0.75,
                )
            for vuln in vulnerabilities:
                self.db.upsert_world_relationship(
                    "mob", mob_name, "vulnerable_to", "damage_or_effect", vuln.lower(),
                    source_topic=kw, provenance="documented", confidence=0.75,
                )
            for drop_item in mob_drops:
                self.db.upsert_world_relationship(
                    "mob", mob_name, "drops_item", "item", drop_item,
                    source_topic=kw, provenance="documented", confidence=0.75,
                )
            if area_name_resolved:
                self.db.upsert_world_relationship(
                    "mob", mob_name, "inhabits_area", "area", area_name_resolved,
                    source_topic=kw, provenance="documented", confidence=0.70,
                )

        # 10) Item
        if is_item:
            item_name = kw.title()
            self._record_entry(
                category="item",
                name=item_name,
                source_topic=kw,
                source_sha256=doc_sha,
                summary=first_summary,
                structured={
                    "item_name": item_name,
                    "min_level": min_level,
                    "wear_slots": wear_slots,
                    "stats": item_stats,
                    "flags": item_flags,
                    "allowed_classes": mentioned_classes,
                    "restrictions": restrictions,
                    "dropped_by": dropped_by,
                    "sold_by": sold_by,
                },
            )
            categories_written.add("item")
            for mob in dropped_by:
                self.db.upsert_world_relationship(
                    "mob", mob, "drops_item", "item", item_name,
                    source_topic=kw, provenance="documented", confidence=0.75,
                )
            for vendor in sold_by:
                self.db.upsert_world_relationship(
                    "shop", vendor, "sells_item", "item", item_name,
                    source_topic=kw, provenance="documented", confidence=0.75,
                )
            for stat_k, stat_v in item_stats.items():
                self.db.upsert_world_relationship(
                    "item", item_name, "grants_stat", "stat", stat_k,
                    conditions={"value": stat_v},
                    source_topic=kw, provenance="documented", confidence=0.75,
                )
            for fl in item_flags:
                self.db.upsert_world_relationship(
                    "item", item_name, "has_flag", "item_flag", fl,
                    source_topic=kw, provenance="documented", confidence=0.75,
                )

        # 11) Shop
        if is_shop:
            shop_name = kw.title()
            self._record_entry(
                category="shop",
                name=shop_name,
                source_topic=kw,
                source_sha256=doc_sha,
                summary=first_summary,
                structured={
                    "shop_name": shop_name,
                    "goods": shop_goods,
                    "vendors": sold_by,
                    "locations": location_hints,
                },
            )
            categories_written.add("shop")
            for good in shop_goods:
                self.db.upsert_world_relationship(
                    "shop", shop_name, "sells_item", "item", good,
                    source_topic=kw, provenance="documented", confidence=0.75,
                )

        # 12) Travel method
        if is_travel:
            tm_name = kw.title()
            self._record_entry(
                category="travel_method",
                name=tm_name,
                source_topic=kw,
                source_sha256=doc_sha,
                summary=travel_instructions[0] if travel_instructions else first_summary,
                structured={
                    "name": tm_name,
                    "keywords": travel_methods_found,
                    "instructions": travel_instructions,
                    "directions": location_hints,
                    "syntax": syntaxes,
                    "min_level": min_level,
                    "restrictions": restrictions,
                },
            )
            categories_written.add("travel_method")
            if area_name_resolved:
                self.db.upsert_world_relationship(
                    "area", area_name_resolved, "reachable_via", "travel_method", tm_name,
                    conditions={"instructions": travel_instructions[:3]},
                    source_topic=kw, provenance="documented", confidence=0.75,
                )

        # 13) Rule
        if is_rule:
            self._record_entry(
                category="rule",
                name=kw.title(),
                source_topic=kw,
                source_sha256=doc_sha,
                summary=first_summary,
                structured={"topic": kw, "restrictions": restrictions, "see_also": see_also},
            )
            categories_written.add("rule")

        # 14) Embedded ASCII Maps
        maps = self.extract_ascii_maps(
            source_topic=kw,
            raw_ansi=raw_ansi,
            plain_text=plain,
            area_hint=area_name_resolved,
            source_sha256=doc_sha,
        )
        if maps:
            categories_written.add("map")

        # 15) Mechanic fallback (or explicit mechanics topic)
        if not categories_written or re.search(
            r"\b(?:mechanic|formula|combat\s+round|tick|regen(?:eration)?|death\s+penalty|experience|alignment|wimpy|encumbrance|hunger|thirst|blood\s+points?)\b",
            plain_low,
        ):
            self._record_entry(
                category="mechanic",
                name=kw.title(),
                source_topic=kw,
                source_sha256=doc_sha,
                summary=first_summary,
                structured={
                    "topic": kw,
                    "min_level": min_level,
                    "costs": costs,
                    "restrictions": restrictions,
                    "see_also": see_also,
                },
            )
            categories_written.add("mechanic")

        # Cross-topic "See also" links
        for ref in see_also:
            if ref.upper() != kw:
                self.db.upsert_world_relationship(
                    "help_topic", kw, "see_also", "help_topic", ref.upper(),
                    source_topic=kw, provenance="documented", confidence=0.80,
                )

        return {
            "keyword": kw,
            "indexed": True,
            "sha256": doc_sha,
            "categories": sorted(categories_written),
            "maps_extracted": len(maps),
        }

    def index_all_help_topics(self, *, incremental: bool = True, max_topics: Optional[int] = None) -> dict[str, int]:
        """Index all captured help topics into structured world intelligence tables."""
        rows = self.db.conn.execute(
            "SELECT primary_keyword, body_plain FROM help_topics WHERE body_plain IS NOT NULL ORDER BY primary_keyword ASC"
        ).fetchall()
        already_indexed: set[tuple[str, str]] = set()
        if incremental:
            for r in self.db.conn.execute(
                "SELECT DISTINCT source_topic, source_sha256 FROM world_knowledge_entries WHERE source_topic != '' AND source_sha256 != ''"
            ).fetchall():
                already_indexed.add((str(r["source_topic"]).upper(), str(r["source_sha256"])))

        processed = 0
        skipped = 0
        maps_total = 0
        for row in rows:
            if max_topics is not None and processed >= max_topics:
                break
            kw = str(row["primary_keyword"]).upper()
            body = str(row["body_plain"] or "")
            sha = _sha256_text(body)
            if incremental and (kw, sha) in already_indexed:
                skipped += 1
                continue
            res = self.extract_help_entry(kw)
            if res.get("indexed"):
                processed += 1
                maps_total += int(res.get("maps_extracted", 0))
            else:
                skipped += 1

        reconcile = self.reconcile_maps_with_live_rooms()
        return {
            "topics_indexed": processed,
            "topics_skipped": skipped,
            "maps_extracted": maps_total,
            "exits_confirmed": reconcile["exits_confirmed"],
        }

    def ingest_structured_tables(self) -> dict[str, int]:
        """Cross-reference existing authoritative DB tables (areas, skills, mob_drops,
        items, shop_items) into the searchable graph without overwriting live precedence."""
        links = 0
        for r in self.db.conn.execute("SELECT class, type, level, name FROM skills").fetchall():
            cat = "spell" if str(r["type"]).lower() == "spell" else "skill"
            self.db.upsert_world_relationship(
                "class", str(r["class"]), f"grants_{cat}", cat, str(r["name"]),
                conditions={"min_level": int(r["level"] or 0)},
                source_topic=f"slist:{r['class']}",
                provenance="documented",
                confidence=0.85,
            )
            links += 1
        for r in self.db.conn.execute(
            "SELECT mob_name, item_name, drop_count FROM mob_drops"
        ).fetchall():
            self.db.upsert_world_relationship(
                "mob", str(r["mob_name"]), "drops_item", "item", str(r["item_name"]),
                conditions={"drop_count": int(r["drop_count"] or 1)},
                source_topic="mob_drops",
                provenance="live_observation",
                confidence=0.90,
            )
            links += 1
        for r in self.db.conn.execute(
            "SELECT name, rec_min_level, rec_max_level, avg_mob_level, author FROM areas"
        ).fetchall():
            self._record_entry(
                category="area",
                name=str(r["name"]),
                source_topic="command:areas",
                source_sha256=_sha256_text(str(r["name"])),
                summary=f"Area {r['name']} (rec {r['rec_min_level']}-{r['rec_max_level']})",
                structured={
                    "area_name": str(r["name"]),
                    "min_level": r["rec_min_level"],
                    "max_level": r["rec_max_level"],
                    "avg_mob_level": r["avg_mob_level"],
                    "author": r["author"],
                },
                provenance="documented",
                confidence=0.85,
            )
        return {"relationships_synced": links}

    # ------------------------------------------------------------------
    # 4. Command response recording (never inventing new capabilities)
    # ------------------------------------------------------------------
    def record_observed_command_response(
        self,
        command_line: str,
        response_lines: list[str],
        *,
        provenance: str = "live_observation",
    ) -> bool:
        """Append a concise real observed response snippet to an already-known
        command (or one confirmed non-`Huh?` live). Never invents syntax."""
        raw_cmd = (command_line or "").strip()
        if not raw_cmd:
            return False
        cmd_word = raw_cmd.split()[0].lower()
        clean_lines = [strip_ansi(l).strip() for l in (response_lines or []) if strip_ansi(l).strip()]
        if not clean_lines:
            return False
        sample = clean_lines[0][:160]
        is_unknown = sample.lower().startswith(("huh?", "what?", "unknown command"))
        existing = self.db.get_command_capability(cmd_word)
        in_registry = self.db.conn.execute(
            "SELECT help_keyword FROM command_registry WHERE LOWER(command_name) = ?",
            (cmd_word,),
        ).fetchone()
        if existing is None and in_registry is None:
            return False
        responses = list(existing["known_responses"]) if existing else []
        if sample not in responses:
            responses.append(sample)
            responses = responses[-15:]
        self.db.upsert_command_capability(
            command_name=cmd_word,
            syntax=existing["syntax"] if existing else [],
            arguments=existing["arguments"] if existing else [],
            requirements=existing["requirements"] if existing else [],
            restrictions=existing["restrictions"] if existing else [],
            aliases=existing["aliases"] if existing else [],
            known_responses=responses,
            help_keyword=(existing["help_keyword"] if existing else (in_registry["help_keyword"] if in_registry else None)),
            help_sha256=existing["help_sha256"] if existing else None,
            provenance=provenance if provenance in WORLD_INTEL_PROVENANCE_RANK else "live_observation",
            confidence=0.95 if (not is_unknown and provenance in {"live_observation", "verified_mechanic"}) else 0.70,
            verified_live=(not is_unknown and provenance in {"live_observation", "verified_mechanic"}) or bool(existing and existing.get("verified_live")),
        )
        return True

    # ------------------------------------------------------------------
    # 5. Live fact recording & explicit contradiction tracking
    # ------------------------------------------------------------------
    def _record_entry(
        self,
        *,
        category: str,
        name: str,
        source_topic: str,
        source_sha256: str,
        summary: str,
        structured: dict[str, Any],
        provenance: str = "documented",
        confidence: float = 0.75,
    ) -> None:
        if category not in WORLD_INTEL_CATEGORIES:
            category = "mechanic"
        ek = _norm_key(category, name)
        existing_rows = self.db.get_world_knowledge_entries(entry_key=ek, limit=20)
        for ex in existing_rows:
            ex_prov = ex.get("provenance", "documented")
            if ex_prov == provenance:
                continue
            ex_struct = ex.get("structured") or {}
            self._detect_and_log_contradictions(
                entity_type=category,
                entity_name=name,
                prior_struct=ex_struct,
                prior_prov=ex_prov,
                prior_source=str(ex.get("source_topic", "")),
                prior_conf=float(ex.get("confidence", 0.5)),
                new_struct=structured,
                new_prov=provenance,
                new_source=source_topic,
                new_conf=confidence,
            )
        self.db.upsert_world_knowledge_entry(
            entry_key=ek,
            category=category,
            name=name,
            source_topic=source_topic.strip().upper() if source_topic else "",
            source_sha256=source_sha256,
            summary=summary,
            structured=structured,
            provenance=provenance,
            confidence=confidence,
        )

    def _detect_and_log_contradictions(
        self,
        *,
        entity_type: str,
        entity_name: str,
        prior_struct: dict[str, Any],
        prior_prov: str,
        prior_source: str,
        prior_conf: float,
        new_struct: dict[str, Any],
        new_prov: str,
        new_source: str,
        new_conf: float,
    ) -> int:
        logged = 0
        shared_keys = set(prior_struct.keys()) & set(new_struct.keys())
        for field in sorted(shared_keys):
            va = prior_struct[field]
            vb = new_struct[field]
            if va is None or vb is None or va == "" or vb == "" or va == [] or vb == [] or va == {} or vb == {}:
                continue
            sa = json.dumps(va, sort_keys=True) if isinstance(va, (dict, list)) else str(va).strip()
            sb = json.dumps(vb, sort_keys=True) if isinstance(vb, (dict, list)) else str(vb).strip()
            if sa.lower() != sb.lower():
                self.db.record_knowledge_contradiction(
                    entity_type=entity_type,
                    entity_name=entity_name,
                    field_name=field,
                    claim_a_value=sa,
                    claim_a_provenance=prior_prov,
                    claim_a_source=prior_source,
                    claim_a_confidence=prior_conf,
                    claim_b_value=sb,
                    claim_b_provenance=new_prov,
                    claim_b_source=new_source,
                    claim_b_confidence=new_conf,
                    status="open",
                    resolution_note="Both claims retained; higher provenance tier takes effective precedence.",
                )
                logged += 1
        return logged

    def record_fact(
        self,
        entity_type: str,
        entity_name: str,
        field_name: str,
        value: Any,
        *,
        source: str,
        provenance: str = "live_observation",
        confidence: float = 0.85,
    ) -> dict[str, Any]:
        """Record a typed fact at a specific provenance tier without erasing facts
        from other tiers, logging explicit contradictions if values differ."""
        if provenance not in WORLD_INTEL_PROVENANCE_RANK:
            raise ValueError(f"Unsupported provenance: {provenance}")
        cat = entity_type if entity_type in WORLD_INTEL_CATEGORIES else "mechanic"
        ek = _norm_key(cat, entity_name)
        existing_same = self.db.get_world_knowledge_entries(
            entry_key=ek, provenance=provenance, limit=1
        )
        merged = dict(existing_same[0]["structured"]) if existing_same else {}
        merged[field_name] = value
        self._record_entry(
            category=cat,
            name=entity_name,
            source_topic=source,
            source_sha256=_sha256_text(json.dumps(merged, sort_keys=True)),
            summary=f"{entity_name}.{field_name} = {value} ({provenance})",
            structured=merged,
            provenance=provenance,
            confidence=confidence,
        )
        return self.get_effective_fact(cat, entity_name, field_name)

    def get_effective_fact(
        self, entity_type: str, entity_name: str, field_name: str
    ) -> dict[str, Any]:
        """Return the highest-precedence value for `(entity_type, entity_name, field_name)`
        alongside all supporting entries across tiers and any recorded contradictions."""
        cat = entity_type if entity_type in WORLD_INTEL_CATEGORIES else "mechanic"
        ek = _norm_key(cat, entity_name)
        rows = self.db.get_world_knowledge_entries(entry_key=ek, limit=25)
        candidates: list[dict[str, Any]] = []
        for r in rows:
            st = r.get("structured") or {}
            if field_name in st and st[field_name] is not None:
                prov = str(r.get("provenance", "documented"))
                candidates.append(
                    {
                        "value": st[field_name],
                        "provenance": prov,
                        "provenance_rank": WORLD_INTEL_PROVENANCE_RANK.get(prov, 0),
                        "confidence": float(r.get("confidence", 0.5)),
                        "source_topic": r.get("source_topic", ""),
                    }
                )
        candidates.sort(key=lambda c: (c["provenance_rank"], c["confidence"]), reverse=True)
        contradictions = [
            c
            for c in self.db.get_knowledge_contradictions(
                entity_type=cat, entity_name=entity_name, limit=50
            )
            if c["field_name"] == field_name
        ]
        winner = candidates[0] if candidates else None
        return {
            "entity_type": cat,
            "entity_name": entity_name,
            "field_name": field_name,
            "effective_value": winner["value"] if winner else None,
            "effective_provenance": winner["provenance"] if winner else None,
            "effective_confidence": winner["confidence"] if winner else 0.0,
            "candidates": candidates,
            "contradictions": contradictions,
            "has_contradiction": bool(contradictions),
        }

    # ------------------------------------------------------------------
    # 6. Searchable graph & travel queries
    # ------------------------------------------------------------------
    def search_entities(
        self,
        query: str,
        *,
        category: Optional[str] = None,
        provenance: Optional[str] = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        rows = self.db.get_world_knowledge_entries(
            category=category, name_query=query, provenance=provenance, limit=limit
        )
        rows.sort(
            key=lambda r: (
                WORLD_INTEL_PROVENANCE_RANK.get(str(r.get("provenance")), 0),
                float(r.get("confidence", 0.0)),
            ),
            reverse=True,
        )
        return rows

    def query_relationships(
        self,
        entity_name: Optional[str] = None,
        *,
        entity_type: Optional[str] = None,
        relation: Optional[str] = None,
        direction: str = "both",
        min_confidence: float = 0.0,
        verified_only: bool = False,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        rows = self.db.query_world_relationships(
            entity_name=entity_name,
            entity_type=entity_type,
            relation=relation,
            direction=direction,
            min_confidence=min_confidence,
            verified_only=verified_only,
            limit=limit,
        )
        rows.sort(
            key=lambda r: (
                WORLD_INTEL_PROVENANCE_RANK.get(str(r.get("provenance")), 0),
                float(r.get("confidence", 0.0)),
            ),
            reverse=True,
        )
        return rows

    def find_travel_methods(self, destination_area: str) -> list[dict[str, Any]]:
        target = (destination_area or "").strip()
        if not target:
            return []
        rels = self.query_relationships(
            entity_name=target, entity_type="area", relation="reachable_via", direction="out", limit=30
        )
        results: list[dict[str, Any]] = []
        for r in rels:
            results.append(
                {
                    "area": target,
                    "method": r["dst_name"],
                    "conditions": r.get("conditions") or {},
                    "provenance": r["provenance"],
                    "confidence": float(r["confidence"]),
                    "source_topic": r.get("source_topic", ""),
                }
            )
        # Also inspect travel_method entries directly matching the destination
        for tm in self.search_entities(target, category="travel_method", limit=15):
            st = tm.get("structured") or {}
            results.append(
                {
                    "area": target,
                    "method": tm["name"],
                    "conditions": {
                        "instructions": st.get("instructions") or [],
                        "syntax": st.get("syntax") or [],
                    },
                    "provenance": tm["provenance"],
                    "confidence": float(tm["confidence"]),
                    "source_topic": tm.get("source_topic", ""),
                }
            )
        results.sort(
            key=lambda x: (
                WORLD_INTEL_PROVENANCE_RANK.get(str(x["provenance"]), 0),
                float(x["confidence"]),
            ),
            reverse=True,
        )
        return results

    def get_map_navigation_hints(self, area_name: str) -> dict[str, Any]:
        """Return confirmed live exits strictly separated from inferred ASCII map edges."""
        maps = self.db.get_ascii_maps(area_name=area_name, limit=25)
        confirmed: list[dict[str, Any]] = []
        inferred: list[dict[str, Any]] = []
        for mp in maps:
            for c in self.db.get_ascii_map_connections(map_id=mp["map_id"], limit=500):
                if c.get("connection_status") == "confirmed_live_exit":
                    confirmed.append(c)
                else:
                    inferred.append(c)
        return {
            "area_name": area_name,
            "map_count": len(maps),
            "associated_room_vnums": sorted(
                {int(v) for mp in maps for v in (mp.get("associated_room_vnums") or [])}
            ),
            "confirmed_live_exits": confirmed,
            "inferred_map_connections": inferred,
        }

    # ------------------------------------------------------------------
    # 7. Character-specific recommendation engine (supports multiclass)
    # ------------------------------------------------------------------
    def recommend_for_character(
        self,
        *,
        level: int,
        classes: list[str] | str,
        known_skills: Optional[set[str] | list[str]] = None,
        equipped_items: Optional[set[str] | list[str]] = None,
        hp_max: Optional[int] = None,
        survivability_score: Optional[float] = None,
        current_area: Optional[str] = None,
        limit: int = 8,
    ) -> dict[str, Any]:
        """Generate tailored progression recommendations ranked with live-verified
        discoveries strictly ahead of documented and map-inferred knowledge."""
        lvl = max(1, int(level or 1))
        class_list = (
            [c.strip() for c in re.split(r"[/,]+", classes) if c.strip()]
            if isinstance(classes, str)
            else [str(c).strip() for c in classes if str(c).strip()]
        )
        class_set_low = {c.lower() for c in class_list}
        known_low = {str(s).strip().lower() for s in (known_skills or ())}
        equipped_low = {str(i).strip().lower() for i in (equipped_items or ())}
        cautious_offset = 0
        if survivability_score is not None and survivability_score < 0.5:
            cautious_offset = -2
        elif hp_max is not None and hp_max < lvl * 12:
            cautious_offset = -1
        effective_lvl = max(1, lvl + cautious_offset)

        # A) Areas
        area_entries = self.db.get_world_knowledge_entries(category="area", limit=300)
        area_best: dict[str, dict[str, Any]] = {}
        for ae in area_entries:
            st = ae.get("structured") or {}
            amin = int(st.get("min_level") or 0)
            amax = int(st.get("max_level")) if st.get("max_level") is not None else amin + 10
            if amin > effective_lvl + 3 or amax < max(1, effective_lvl - 10):
                continue
            prov = str(ae.get("provenance", "documented"))
            rank = WORLD_INTEL_PROVENANCE_RANK.get(prov, 0)
            mid = (amin + amax) / 2.0
            fit = max(0.0, 1.0 - abs(mid - effective_lvl) / 15.0)
            score = round(rank * 10.0 + fit * 5.0 + float(ae.get("confidence", 0.5)), 3)
            k = ae["name"].lower()
            cand = {
                "area_name": ae["name"],
                "min_level": amin,
                "max_level": amax,
                "provenance": prov,
                "confidence": float(ae.get("confidence", 0.5)),
                "score": score,
                "travel_methods": [t["method"] for t in self.find_travel_methods(ae["name"])[:3]],
                "is_current": bool(current_area and current_area.strip().lower() == k),
            }
            if k not in area_best or cand["score"] > area_best[k]["score"]:
                area_best[k] = cand
        recommended_areas = sorted(area_best.values(), key=lambda x: x["score"], reverse=True)[:limit]

        # B) Skills & Spells (multiclass union + prerequisites)
        ability_recs: list[dict[str, Any]] = []
        seen_abilities: set[str] = set()
        for cls in class_list:
            for rel_type in ("grants_skill", "grants_spell"):
                rels = self.query_relationships(
                    entity_name=cls, entity_type="class", relation=rel_type, direction="out", limit=200
                )
                for r in rels:
                    ab_name = str(r["dst_name"])
                    if ab_name.lower() in known_low or ab_name.lower() in seen_abilities:
                        continue
                    cond = r.get("conditions") or {}
                    req_lvl = int(cond.get("min_level") or 0)
                    if req_lvl > lvl + 2:
                        continue
                    prereq_rels = self.query_relationships(
                        entity_name=ab_name, relation="requires_prerequisite", direction="out", limit=20
                    )
                    missing_prereqs = [
                        pr["dst_name"] for pr in prereq_rels if pr["dst_name"].lower() not in known_low
                    ]
                    seen_abilities.add(ab_name.lower())
                    prov = str(r["provenance"])
                    ability_recs.append(
                        {
                            "name": ab_name,
                            "type": "spell" if rel_type == "grants_spell" else "skill",
                            "for_class": cls,
                            "min_level": req_lvl,
                            "unlocked_now": req_lvl <= lvl,
                            "missing_prerequisites": missing_prereqs,
                            "ready": req_lvl <= lvl and not missing_prereqs,
                            "provenance": prov,
                            "confidence": float(r["confidence"]),
                        }
                    )
        ability_recs.sort(
            key=lambda a: (
                int(a["ready"]),
                WORLD_INTEL_PROVENANCE_RANK.get(str(a["provenance"]), 0),
                -int(a["min_level"]),
                a["name"],
            ),
            reverse=True,
        )

        # C) Target equipment upgrades + mob/shop acquisition sources
        gear_recs: list[dict[str, Any]] = []
        for ie in self.db.get_world_knowledge_entries(category="item", limit=300):
            if ie["name"].lower() in equipped_low:
                continue
            st = ie.get("structured") or {}
            req_lvl = int(st.get("min_level") or 0)
            if req_lvl > lvl + 3:
                continue
            allowed = [str(c).lower() for c in (st.get("allowed_classes") or [])]
            if allowed and class_set_low and not (class_set_low & set(allowed)):
                continue
            stats = st.get("stats") or {}
            stat_score = sum(float(v) for v in stats.values() if isinstance(v, (int, float)))
            drop_sources = [
                r["src_name"]
                for r in self.query_relationships(
                    entity_name=ie["name"], entity_type="item", relation="drops_item", direction="in", limit=10
                )
            ]
            shop_sources = [
                r["src_name"]
                for r in self.query_relationships(
                    entity_name=ie["name"], entity_type="item", relation="sells_item", direction="in", limit=10
                )
            ]
            prov = str(ie.get("provenance", "documented"))
            gear_recs.append(
                {
                    "item_name": ie["name"],
                    "min_level": req_lvl,
                    "wear_slots": st.get("wear_slots") or [],
                    "stats": stats,
                    "flags": st.get("flags") or [],
                    "stat_score": stat_score,
                    "dropped_by": drop_sources,
                    "sold_by": shop_sources,
                    "provenance": prov,
                    "confidence": float(ie.get("confidence", 0.5)),
                }
            )
        gear_recs.sort(
            key=lambda g: (
                WORLD_INTEL_PROVENANCE_RANK.get(str(g["provenance"]), 0),
                float(g["stat_score"]),
                float(g["confidence"]),
            ),
            reverse=True,
        )

        # D) Quests
        quest_recs: list[dict[str, Any]] = []
        for qe in self.db.get_world_knowledge_entries(category="quest", limit=200):
            st = qe.get("structured") or {}
            qmin = int(st.get("min_level") or 0)
            qmax = int(st.get("max_level")) if st.get("max_level") is not None else qmin + 15
            if qmin > effective_lvl + 2 or qmax < max(1, effective_lvl - 12):
                continue
            quest_recs.append(
                {
                    "quest_name": qe["name"],
                    "min_level": qmin,
                    "max_level": qmax,
                    "givers": st.get("givers") or [],
                    "rewards": st.get("rewards") or [],
                    "prerequisites": st.get("prerequisites") or [],
                    "provenance": str(qe.get("provenance", "documented")),
                    "confidence": float(qe.get("confidence", 0.5)),
                }
            )
        quest_recs.sort(
            key=lambda q: (
                WORLD_INTEL_PROVENANCE_RANK.get(str(q["provenance"]), 0),
                float(q["confidence"]),
                -int(q["min_level"]),
            ),
            reverse=True,
        )

        # E) Mob selection hints
        mob_recs: list[dict[str, Any]] = []
        for me in self.db.get_world_knowledge_entries(category="mob", limit=200):
            st = me.get("structured") or {}
            mmin = int(st.get("min_level") or 0)
            if mmin > effective_lvl + 2:
                continue
            mob_recs.append(
                {
                    "mob_name": me["name"],
                    "min_level": mmin,
                    "immunities": st.get("immunities") or [],
                    "vulnerabilities": st.get("vulnerabilities") or [],
                    "drops": st.get("drops") or [],
                    "provenance": str(me.get("provenance", "documented")),
                    "confidence": float(me.get("confidence", 0.5)),
                }
            )
        mob_recs.sort(
            key=lambda m: (
                WORLD_INTEL_PROVENANCE_RANK.get(str(m["provenance"]), 0),
                float(m["confidence"]),
            ),
            reverse=True,
        )

        # F) Exploration targets (map-inferred links explicitly tagged)
        exploration_targets: list[dict[str, Any]] = []
        if current_area:
            nav = self.get_map_navigation_hints(current_area)
            for edge in nav["inferred_map_connections"][:limit]:
                exploration_targets.append(
                    {
                        "area_name": current_area,
                        "from_label": edge["from_label"],
                        "to_label": edge["to_label"],
                        "direction": edge["direction"],
                        "connection_status": edge["connection_status"],
                        "provenance": edge["provenance"],
                        "requires_live_probe": True,
                    }
                )

        return {
            "character_profile": {
                "level": lvl,
                "effective_level": effective_lvl,
                "classes": class_list,
                "current_area": current_area,
            },
            "areas": recommended_areas,
            "abilities": ability_recs[:limit],
            "equipment": gear_recs[:limit],
            "quests": quest_recs[:limit],
            "mobs": mob_recs[:limit],
            "exploration_targets": exploration_targets,
        }

    def get_combat_action_guidance(
        self, mob_name: str, candidate_actions: list[str]
    ) -> dict[str, Any]:
        """Evaluate candidate combat actions against documented and live-verified
        mob immunities, resistances, vulnerabilities, and documented syntax/costs."""
        target = (mob_name or "").strip()
        imm: dict[str, str] = {}
        vuln: dict[str, str] = {}
        for r in self.query_relationships(target, entity_type="mob", relation="immune_to", direction="out", limit=50):
            imm.setdefault(r["dst_name"].lower(), r["provenance"])
        for r in self.query_relationships(target, entity_type="mob", relation="vulnerable_to", direction="out", limit=50):
            vuln.setdefault(r["dst_name"].lower(), r["provenance"])

        element_aliases: dict[str, tuple[str, ...]] = {
            "cold": ("cold", "frost", "ice", "chill", "blizzard", "freeze"),
            "fire": ("fire", "flame", "burn", "blaze", "inferno", "scorch"),
            "electricity": ("electricity", "electric", "lightning", "shock", "spark", "bolt"),
            "lightning": ("lightning", "shock", "electric", "spark"),
            "poison": ("poison", "venom", "toxic", "plague"),
            "acid": ("acid", "corrode", "caustic"),
            "holy": ("holy", "sacred", "divine", "smite"),
            "drain": ("drain", "vampiric", "wither", "necrotic"),
        }

        def _matches_trait(action_low: str, trait: str) -> bool:
            tokens = element_aliases.get(trait, (trait,))
            return any(tok in action_low for tok in tokens) or (action_low in trait)

        avoid: list[dict[str, Any]] = []
        prefer: list[dict[str, Any]] = []
        neutral: list[str] = []
        for act in candidate_actions:
            alow = act.strip().lower()
            matched_imm = next((k for k in imm if _matches_trait(alow, k)), None)
            matched_vuln = next((k for k in vuln if _matches_trait(alow, k)), None)
            if matched_imm:
                avoid.append({"action": act, "reason": f"immune_to:{matched_imm}", "provenance": imm[matched_imm]})
            elif matched_vuln:
                prefer.append({"action": act, "reason": f"vulnerable_to:{matched_vuln}", "provenance": vuln[matched_vuln]})
            else:
                neutral.append(act)
        return {
            "mob_name": target,
            "immunities": imm,
            "vulnerabilities": vuln,
            "prefer": prefer,
            "avoid": avoid,
            "neutral": neutral,
        }

    def get_summary(self) -> dict[str, Any]:
        summary = self.db.get_world_intelligence_summary()
        summary["hlist_completeness"] = self.db.get_hlist_completeness_report(include_missing_limit=25)
        return summary

    # ------------------------------------------------------------------
    # Internal room/area matching helpers
    # ------------------------------------------------------------------
    def _load_area_names(self) -> list[str]:
        rows = self.db.conn.execute("SELECT name FROM areas ORDER BY LENGTH(name) DESC").fetchall()
        return [str(r["name"]) for r in rows if r["name"]]

    def _match_area_name(
        self, source_topic: str, plain_text: str, known_areas: list[str]
    ) -> Optional[str]:
        t_low = source_topic.strip().lower()
        for a in known_areas:
            if a.lower() == t_low or a.lower() in t_low:
                return a
        p_low = plain_text.lower()
        for a in known_areas:
            if len(a) >= 4 and a.lower() in p_low:
                return a
        return None

    def _lookup_room_vnum(self, label: str, area_name: Optional[str]) -> Optional[int]:
        clean = label.strip().lower()
        if not clean:
            return None
        if area_name:
            row = self.db.conn.execute(
                "SELECT vnum FROM rooms WHERE LOWER(area) = LOWER(?) AND (LOWER(title) = ? OR LOWER(title) LIKE ?) LIMIT 1",
                (area_name, clean, f"%{clean}%"),
            ).fetchone()
            if row:
                return int(row["vnum"])
        row = self.db.conn.execute(
            "SELECT vnum FROM rooms WHERE LOWER(title) = ? LIMIT 1",
            (clean,),
        ).fetchone()
        return int(row["vnum"]) if row else None

    def _match_room_vnums_for_map(
        self, nodes: list[dict[str, Any]], area_name: Optional[str]
    ) -> list[int]:
        vnums: set[int] = set()
        for n in nodes:
            lbl = str(n.get("label") or "").strip()
            v = self._lookup_room_vnum(lbl, area_name)
            if v is not None:
                vnums.add(v)
        return sorted(vnums)
