"""Live Cartobot Web Client, Fault-Isolated Sync, SAVEPOINT Importer & Reconciliation.

Python 3.10+ stdlib only.

Target site: ``https://gangien8000.ngrok.app/`` (``index.html``, ``areas.html``,
``vnums.html``, ``mobs.html``, ``items.html``, ``maps/*.dot``).

Strict architectural guarantees:
- **100% Optional & Fault-Isolated**: DNS/TCP timeouts, HTTP 429/500, malformed
  HTML, schema drift, or ``enabled=False`` NEVER raise into or delay bot
  startup or autonomous gameplay. Offline cached tables are always usable.
- **SQLite SAVEPOINT Atomicity**: Multi-table imports execute inside a SQLite
  ``SAVEPOINT`` so mid-import exceptions roll back cleanly with zero partial rows.
- **Strict Provenance & Safety**: Cartobot web records NEVER overwrite local
  empirical observations, NEVER set ``verified=1``, NEVER convert Town of
  Blackmoor's Cartobot ``danger`` flag into lethal ``rooms.dangerous = 1``, and
  filter AFK/non-mob player rows via ``is_non_mob_entity``.
"""

from __future__ import annotations

import hashlib
import html as _html
import json
import logging
import re
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from html.parser import HTMLParser
from typing import Any, Callable, Optional

from dod_bot_pkg.db import BotDatabase, utc_now_iso
from dod_bot_pkg.parser import is_non_mob_entity, strip_ansi
from dod_bot_pkg.supplies import normalize_currency_to_copper

logger = logging.getLogger("dod_cartobot_web")

DEFAULT_CARTOBOT_BASE_URL = "https://gangien8000.ngrok.app"

_DIR_MAP: dict[str, str] = {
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

_TOWN_BLACKMOOR_RE = re.compile(r"\btown\s+of\s+blackmoor\b", re.IGNORECASE)
_VNUM_RANGE_RE = re.compile(r"#?(\d+)\s*[–-]\s*#?(\d+)")
_INT_RE = re.compile(r"-?\d+")
_EXIT_TOKEN_RE = re.compile(
    r"\b(northeast|northwest|southeast|southwest|north|south|east|west|down|up|ne|nw|se|sw|n|s|e|w|u|d)\b"
    r"\s*(?:[:=]|->|→)\s*"
    r"(#?\d+|\?)",
    re.IGNORECASE,
)
_LOCKED_PAREN_RE = re.compile(r"\(([^)]*lock[^)]*)\)|\[([^\]]*lock[^\]]*)\]", re.IGNORECASE)
_DOT_NODE_RE = re.compile(
    r'^\s*"?(\d+)"?\s*\[([^\]]+)\]',
    re.MULTILINE,
)
_DOT_EDGE_RE = re.compile(
    r'^\s*"?(\d+)"?\s*(?:->|--)\s*"?(\d+|\?)"?\s*(?:\[([^\]]*)\])?',
    re.MULTILINE,
)
_DOT_LABEL_ATTR_RE = re.compile(r'\blabel\s*=\s*"([^"]*)"', re.IGNORECASE)
_CARTOBOT_PLAYER_OR_AFK_RE = re.compile(
    r"(?:^\s*[\(\[]\s*afk\s*[\)\]]|\bis\s+(?:idling|standing|resting|sleeping|sitting)\s+here\b)",
    re.IGNORECASE,
)


def _canon_dir(tok: str) -> Optional[str]:
    return _DIR_MAP.get(str(tok or "").strip().lower())


def is_town_of_blackmoor(area_name: Optional[str]) -> bool:
    """True if `area_name` refers to Town of Blackmoor (guarded against town danger-flag conflation)."""
    a = str(area_name or "").strip()
    if not a:
        return False
    return bool(_TOWN_BLACKMOOR_RE.search(a) or a.lower() == "blackmoor")


def sanitize_cartobot_room_flags(area_name: Optional[str], raw_flags: str) -> str:
    """Keep raw metadata transparent while guarding Town of Blackmoor against false combat-danger tags."""
    flags = str(raw_flags or "").strip()
    if not flags:
        return ""
    if is_town_of_blackmoor(area_name):
        # Preserve non-combat/healer/safe metadata and rewrite bare 'danger' to non-lethal advisory token
        tokens = [t.strip() for t in re.split(r"[,;/|\s]+", flags) if t.strip()]
        cleaned: list[str] = []
        for t in tokens:
            if t.lower() in ("danger", "dangerous"):
                cleaned.append("town_caution_ignored")
            else:
                cleaned.append(t)
        return ",".join(dict.fromkeys(cleaned))
    return flags


def _make_key(text: str, prefix: str = "cb") -> str:
    norm = re.sub(r"[^a-z0-9]+", "_", str(text or "").strip().lower()).strip("_")
    digest = hashlib.sha256(str(text or "").encode("utf-8", errors="ignore")).hexdigest()[:10]
    if norm:
        return f"{prefix}:{norm[:48]}:{digest}"
    return f"{prefix}:{digest}"


class _HTMLTableAndLinkParser(HTMLParser):
    """Tolerant stdlib HTML parser extracting tables (headers + rows + cell links) and standalone links."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.tables: list[dict[str, Any]] = []
        self.links: list[dict[str, str]] = []
        self.text_lines: list[str] = []

        self._in_table = False
        self._current_table: Optional[dict[str, Any]] = None
        self._in_tr = False
        self._current_row: list[str] = []
        self._current_row_links: list[list[str]] = []
        self._current_row_is_header = False
        self._in_cell = False
        self._cell_parts: list[str] = []
        self._cell_links: list[str] = []
        self._in_link = False
        self._link_href = ""
        self._link_parts: list[str] = []
        self._ignore_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, Optional[str]]]) -> None:
        t = tag.lower()
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        if t in ("script", "style"):
            self._ignore_depth += 1
            return
        if self._ignore_depth > 0:
            return
        if t == "a":
            href = attr_map.get("href", "").strip()
            self._in_link = True
            self._link_href = href
            self._link_parts = []
            if self._in_cell and href:
                self._cell_links.append(href)
        elif t == "table":
            self._in_table = True
            self._current_table = {"headers": [], "rows": [], "row_links": []}
        elif t == "tr" and self._in_table:
            self._in_tr = True
            self._current_row = []
            self._current_row_links = []
            self._current_row_is_header = False
        elif t in ("th", "td") and self._in_tr:
            self._in_cell = True
            self._cell_parts = []
            self._cell_links = []
            if t == "th":
                self._current_row_is_header = True
        elif t in ("br", "p", "li", "div", "tr", "pre"):
            if self._in_cell and t == "br":
                self._cell_parts.append(" ")
            self.text_lines.append("\n")

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in ("script", "style"):
            if self._ignore_depth > 0:
                self._ignore_depth -= 1
            return
        if self._ignore_depth > 0:
            return
        if t == "a" and self._in_link:
            link_text = re.sub(r"\s+", " ", "".join(self._link_parts)).strip()
            if self._link_href:
                self.links.append({"href": self._link_href, "text": link_text})
            self._in_link = False
            self._link_href = ""
            self._link_parts = []
        elif t in ("th", "td") and self._in_cell:
            cell_txt = re.sub(r"\s+", " ", "".join(self._cell_parts)).strip()
            self._current_row.append(cell_txt)
            self._current_row_links.append(list(self._cell_links))
            self._in_cell = False
            self._cell_parts = []
            self._cell_links = []
        elif t == "tr" and self._in_tr and self._current_table is not None:
            if any(c for c in self._current_row):
                if self._current_row_is_header and not self._current_table["headers"]:
                    self._current_table["headers"] = list(self._current_row)
                else:
                    self._current_table["rows"].append(list(self._current_row))
                    self._current_table["row_links"].append(list(self._current_row_links))
            self._in_tr = False
            self._current_row = []
            self._current_row_links = []
        elif t == "table" and self._in_table and self._current_table is not None:
            if self._current_table["rows"] or self._current_table["headers"]:
                self.tables.append(self._current_table)
            self._in_table = False
            self._current_table = None

    def handle_data(self, data: str) -> None:
        if self._ignore_depth > 0:
            return
        if self._in_link:
            self._link_parts.append(data)
        if self._in_cell:
            self._cell_parts.append(data)
        self.text_lines.append(data)


def _parse_html_structure(html_text: str) -> _HTMLTableAndLinkParser:
    parser = _HTMLTableAndLinkParser()
    try:
        parser.feed(html_text or "")
        parser.close()
    except Exception:
        pass
    return parser


def _safe_int(val: Any, default: Optional[int] = None) -> Optional[int]:
    if val is None:
        return default
    if isinstance(val, int) and not isinstance(val, bool):
        return val
    m = _INT_RE.search(str(val))
    if m:
        try:
            return int(m.group(0))
        except ValueError:
            return default
    return default


def parse_cartobot_exits_text(raw_exits: str) -> list[dict[str, Any]]:
    """Parse Cartobot exit strings such as `n:#1702 e:? w:#1705(locked)` cleanly."""
    text = strip_ansi(str(raw_exits or "")).strip()
    if not text:
        return []
    parsed: list[dict[str, Any]] = []
    seen_dirs: set[str] = set()

    # Walk matches with small trailing window so (locked) / [locked] next to an exit binds to it
    matches = list(_EXIT_TOKEN_RE.finditer(text))
    for idx, m in enumerate(matches):
        d_canon = _canon_dir(m.group(1))
        if not d_canon or d_canon in seen_dirs:
            continue
        dest_tok = m.group(2).strip()
        next_start = matches[idx + 1].start() if idx + 1 < len(matches) else len(text)
        trailer = text[m.end() : min(next_start, m.end() + 24)]
        raw_token = text[m.start() : m.end()] + (trailer.strip() if _LOCKED_PAREN_RE.search(trailer) else "")
        is_locked = bool(_LOCKED_PAREN_RE.search(trailer))
        is_incomplete = dest_tok == "?"
        to_vnum: Optional[int] = None
        if not is_incomplete:
            v = _safe_int(dest_tok.lstrip("#"))
            if v is not None:
                to_vnum = v
            else:
                is_incomplete = True
        parsed.append(
            {
                "direction": d_canon,
                "to_vnum": to_vnum,
                "is_locked": is_locked,
                "is_incomplete": is_incomplete,
                "raw_token": raw_token.strip()[:80],
            }
        )
        seen_dirs.add(d_canon)
    return parsed


def parse_cartobot_index_html(html_text: str) -> dict[str, Any]:
    """Parse index.html for discovered subpage URLs, `.dot` map links, and state timestamps."""
    p = _parse_html_structure(html_text)
    flat_text = strip_ansi("".join(p.text_lines))
    subpages: list[str] = []
    dot_urls: list[str] = []
    for lnk in p.links:
        href = lnk["href"].strip()
        low = href.lower()
        if low.endswith(".dot"):
            if href not in dot_urls:
                dot_urls.append(href)
        elif low.endswith(".html") or any(x in low for x in ("vnum", "area", "mob", "item")):
            if href not in subpages:
                subpages.append(href)

    ts_match = re.search(
        r"(?:updated|generated|snapshot|state|timestamp)[:\s]+([0-9T:\-Z ]{8,32})",
        flat_text,
        re.IGNORECASE,
    )
    return {
        "subpages": subpages,
        "dot_urls": dot_urls,
        "source_state_ts": ts_match.group(1).strip() if ts_match else None,
        "tables": p.tables,
    }


def parse_cartobot_areas_html(html_text: str) -> list[dict[str, Any]]:
    """Parse areas.html (or index area table) cleanly without crashing on missing columns."""
    p = _parse_html_structure(html_text)
    areas: list[dict[str, Any]] = []
    seen: set[str] = set()

    for tbl in p.tables:
        headers = [h.strip().lower() for h in tbl.get("headers") or []]
        if not headers and tbl.get("rows"):
            # Heuristic: first row might not be marked <th>
            first = [c.strip().lower() for c in tbl["rows"][0]]
            if any("area" in c or "vnum" in c or "room" in c for c in first):
                headers = first
                rows = tbl["rows"][1:]
                row_links = (tbl.get("row_links") or [])[1:]
            else:
                rows = tbl["rows"]
                row_links = tbl.get("row_links") or []
        else:
            rows = tbl.get("rows") or []
            row_links = tbl.get("row_links") or []

        def _col(names: tuple[str, ...], default_idx: Optional[int] = None) -> Optional[int]:
            for nm in names:
                for i, h in enumerate(headers):
                    if nm in h:
                        return i
            return default_idx

        idx_area = _col(("area", "zone", "name"), 0)
        idx_vnums = _col(("vnum", "range"))
        idx_rooms = _col(("room", "count"))
        idx_unexp = _col(("unexplored", "missing", "open"))
        idx_danger = _col(("danger", "hazard"))
        idx_status = _col(("status", "notes", "progress"))

        if headers and not any("area" in h or "zone" in h for h in headers):
            continue

        for r_i, row in enumerate(rows):
            if idx_area is None or idx_area >= len(row):
                continue
            area_name = strip_ansi(row[idx_area]).strip()
            if not area_name or area_name.lower() in ("area", "zone", "total"):
                continue
            key = area_name.lower()
            if key in seen:
                continue
            seen.add(key)

            v_min: Optional[int] = None
            v_max: Optional[int] = None
            if idx_vnums is not None and idx_vnums < len(row):
                m_vr = _VNUM_RANGE_RE.search(row[idx_vnums])
                if m_vr:
                    v_min, v_max = int(m_vr.group(1)), int(m_vr.group(2))
                else:
                    single = _safe_int(row[idx_vnums])
                    if single is not None:
                        v_min = v_max = single

            links_here: list[str] = []
            if r_i < len(row_links):
                for cell_links in row_links[r_i]:
                    links_here.extend(cell_links)
            dot_url = next((l for l in links_here if l.lower().endswith(".dot")), None)
            html_url = next((l for l in links_here if l.lower().endswith(".html")), None)
            slug = None
            if dot_url:
                slug = dot_url.rsplit("/", 1)[-1].rsplit(".", 1)[0]
            elif html_url:
                slug = html_url.rsplit("/", 1)[-1].rsplit(".", 1)[0]
            else:
                slug = re.sub(r"[^a-z0-9]+", "_", key).strip("_")

            raw_danger = _safe_int(row[idx_danger], 0) if (idx_danger is not None and idx_danger < len(row)) else 0
            danger_rooms = 0 if is_town_of_blackmoor(area_name) else max(0, int(raw_danger or 0))
            areas.append(
                {
                    "area": area_name,
                    "slug": slug,
                    "vnum_min": v_min,
                    "vnum_max": v_max,
                    "room_count": max(0, int(_safe_int(row[idx_rooms], 0) or 0)) if (idx_rooms is not None and idx_rooms < len(row)) else 0,
                    "unexplored_exits": max(0, int(_safe_int(row[idx_unexp], 0) or 0)) if (idx_unexp is not None and idx_unexp < len(row)) else 0,
                    "danger_rooms": danger_rooms,
                    "status_text": strip_ansi(row[idx_status]).strip() if (idx_status is not None and idx_status < len(row)) else "",
                    "dot_url": dot_url,
                    "html_url": html_url,
                }
            )
    return areas


def parse_cartobot_vnums_html(html_text: str) -> dict[str, Any]:
    """Parse vnums.html extracting rooms and directional exits (with `?` and `(locked)` flags)."""
    p = _parse_html_structure(html_text)
    rooms: list[dict[str, Any]] = []
    exits: list[dict[str, Any]] = []
    seen_vnums: set[int] = set()

    for tbl in p.tables:
        headers = [h.strip().lower() for h in tbl.get("headers") or []]
        rows = tbl.get("rows") or []
        if not headers and rows:
            first = [c.strip().lower() for c in rows[0]]
            if any("vnum" in c or "exit" in c for c in first):
                headers = first
                rows = rows[1:]

        def _col(names: tuple[str, ...], fallback: Optional[int] = None) -> Optional[int]:
            for nm in names:
                for i, h in enumerate(headers):
                    if nm in h:
                        return i
            return fallback

        idx_vnum = _col(("vnum", "id"), 0)
        idx_name = _col(("name", "title", "room"), 1)
        idx_area = _col(("area", "zone"), 2)
        idx_flags = _col(("flag", "tags"))
        idx_visits = _col(("visit", "seen"))
        idx_exits = _col(("exit", "dir", "link"))

        if headers and not any("vnum" in h or "room" in h or "exit" in h for h in headers):
            continue

        for row in rows:
            if idx_vnum is None or idx_vnum >= len(row):
                continue
            vnum = _safe_int(row[idx_vnum].lstrip("#"))
            if vnum is None or vnum <= 0 or vnum in seen_vnums:
                continue
            seen_vnums.add(vnum)
            name = strip_ansi(row[idx_name]).strip() if (idx_name is not None and idx_name < len(row)) else f"Room #{vnum}"
            area = strip_ansi(row[idx_area]).strip() if (idx_area is not None and idx_area < len(row)) else "Unknown"
            raw_flags = strip_ansi(row[idx_flags]).strip() if (idx_flags is not None and idx_flags < len(row)) else ""
            flags = sanitize_cartobot_room_flags(area, raw_flags)
            visits = max(0, int(_safe_int(row[idx_visits], 0) or 0)) if (idx_visits is not None and idx_visits < len(row)) else 0
            raw_exits = strip_ansi(row[idx_exits]).strip() if (idx_exits is not None and idx_exits < len(row)) else ""
            if not raw_exits and len(row) > 3:
                # Fallback scan across trailing cells for `dir:#vnum` patterns
                for cell in row[3:]:
                    if _EXIT_TOKEN_RE.search(cell):
                        raw_exits = strip_ansi(cell).strip()
                        break

            rooms.append(
                {
                    "vnum": vnum,
                    "name": name or f"Room #{vnum}",
                    "area": area or "Unknown",
                    "area_slug": re.sub(r"[^a-z0-9]+", "_", (area or "unknown").lower()).strip("_"),
                    "flags": flags,
                    "visits": visits,
                    "raw_exits": raw_exits,
                }
            )
            for ex in parse_cartobot_exits_text(raw_exits):
                exits.append({"from_vnum": vnum, **ex})

    # Fallback line-based parser when vnums.html uses <pre> or plain rows instead of <table>
    if not rooms:
        flat = strip_ansi("".join(p.text_lines))
        line_re = re.compile(
            r"^\s*#?(\d{2,6})\s*\|\s*([^|\n]+?)\s*\|\s*([^|\n]+?)(?:\s*\|\s*([^|\n]*))?(?:\s*\|\s*([^\n]*))?$",
            re.MULTILINE,
        )
        for lm in line_re.finditer(flat):
            vnum = int(lm.group(1))
            if vnum in seen_vnums:
                continue
            seen_vnums.add(vnum)
            name = lm.group(2).strip()
            area = lm.group(3).strip()
            col4 = (lm.group(4) or "").strip()
            col5 = (lm.group(5) or "").strip()
            raw_exits = col5 if _EXIT_TOKEN_RE.search(col5) else (col4 if _EXIT_TOKEN_RE.search(col4) else "")
            raw_flags = col4 if raw_exits != col4 else ""
            rooms.append(
                {
                    "vnum": vnum,
                    "name": name or f"Room #{vnum}",
                    "area": area or "Unknown",
                    "area_slug": re.sub(r"[^a-z0-9]+", "_", (area or "unknown").lower()).strip("_"),
                    "flags": sanitize_cartobot_room_flags(area, raw_flags),
                    "visits": 0,
                    "raw_exits": raw_exits,
                }
            )
            for ex in parse_cartobot_exits_text(raw_exits):
                exits.append({"from_vnum": vnum, **ex})

    return {"rooms": rooms, "exits": exits}


def parse_cartobot_mobs_html(html_text: str) -> list[dict[str, Any]]:
    """Parse mobs.html cleanly while filtering AFK / player presence rows via `is_non_mob_entity`."""
    p = _parse_html_structure(html_text)
    mobs: list[dict[str, Any]] = []
    seen: set[str] = set()

    for tbl in p.tables:
        headers = [h.strip().lower() for h in tbl.get("headers") or []]
        rows = tbl.get("rows") or []
        if not headers and rows:
            first = [c.strip().lower() for c in rows[0]]
            if any("mob" in c or "name" in c or "level" in c or "kill" in c for c in first):
                headers = first
                rows = rows[1:]

        def _col(names: tuple[str, ...], fallback: Optional[int] = None) -> Optional[int]:
            for nm in names:
                for i, h in enumerate(headers):
                    if nm in h:
                        return i
            return fallback

        idx_mob = _col(("mob", "name", "line", "entity"), 0)
        idx_kw = _col(("keyword", "kw"))
        idx_lvl = _col(("level", "lvl"))
        idx_wins = _col(("win", "kill"))
        idx_flees = _col(("flee",))
        idx_deaths = _col(("death",))
        idx_areas = _col(("area", "zone"))
        idx_notes = _col(("note", "info", "remark"))

        for row in rows:
            if idx_mob is None or idx_mob >= len(row):
                continue
            mob_line = strip_ansi(row[idx_mob]).strip()
            if not mob_line or mob_line.lower() in ("mob", "name", "total"):
                continue
            if _CARTOBOT_PLAYER_OR_AFK_RE.search(mob_line) or is_non_mob_entity(mob_line):
                continue
            mkey = _make_key(mob_line, prefix="mob")
            if mkey in seen:
                continue
            seen.add(mkey)

            raw_areas = strip_ansi(row[idx_areas]).strip() if (idx_areas is not None and idx_areas < len(row)) else ""
            guessed_areas = [
                a.strip() for a in re.split(r"[,;/|]+", raw_areas) if a.strip()
            ]
            mobs.append(
                {
                    "mob_key": mkey,
                    "mob_line": mob_line,
                    "keyword": strip_ansi(row[idx_kw]).strip() if (idx_kw is not None and idx_kw < len(row) and row[idx_kw].strip()) else None,
                    "kill_level": _safe_int(row[idx_lvl]) if (idx_lvl is not None and idx_lvl < len(row)) else None,
                    "wins": max(0, int(_safe_int(row[idx_wins], 0) or 0)) if (idx_wins is not None and idx_wins < len(row)) else 0,
                    "flees": max(0, int(_safe_int(row[idx_flees], 0) or 0)) if (idx_flees is not None and idx_flees < len(row)) else 0,
                    "deaths": max(0, int(_safe_int(row[idx_deaths], 0) or 0)) if (idx_deaths is not None and idx_deaths < len(row)) else 0,
                    "notes": strip_ansi(row[idx_notes]).strip() if (idx_notes is not None and idx_notes < len(row)) else "",
                    "guessed_areas": guessed_areas,
                }
            )
    return mobs


def parse_cartobot_items_html(html_text: str) -> list[dict[str, Any]]:
    """Parse items.html extracting equipment stats, prices, drops/shops, and room vnums."""
    p = _parse_html_structure(html_text)
    items: list[dict[str, Any]] = []
    seen: set[str] = set()

    for tbl in p.tables:
        headers = [h.strip().lower() for h in tbl.get("headers") or []]
        rows = tbl.get("rows") or []
        if not headers and rows:
            first = [c.strip().lower() for c in rows[0]]
            if any("item" in c or "name" in c or "price" in c or "source" in c for c in first):
                headers = first
                rows = rows[1:]

        def _col(names: tuple[str, ...], fallback: Optional[int] = None) -> Optional[int]:
            for nm in names:
                for i, h in enumerate(headers):
                    if nm in h:
                        return i
            return fallback

        idx_name = _col(("item", "name"), 0)
        idx_how = _col(("how", "obtain", "method"))
        idx_mob = _col(("mob", "vendor", "shopkeeper", "source"))
        idx_area = _col(("area", "zone"))
        idx_vnum = _col(("vnum", "room"))
        idx_price = _col(("price", "cost", "value"))
        idx_loot = _col(("loot", "count", "drops"))
        idx_stats = _col(("identif", "stat", "notes", "detail"))

        for row in rows:
            if idx_name is None or idx_name >= len(row):
                continue
            item_name = strip_ansi(row[idx_name]).strip()
            if not item_name or item_name.lower() in ("item", "name", "total"):
                continue
            if _CARTOBOT_PLAYER_OR_AFK_RE.search(item_name):
                continue
            area_name = strip_ansi(row[idx_area]).strip() if (idx_area is not None and idx_area < len(row) and row[idx_area].strip()) else None
            mob_source = strip_ansi(row[idx_mob]).strip() if (idx_mob is not None and idx_mob < len(row) and row[idx_mob].strip()) else None
            if mob_source and (_CARTOBOT_PLAYER_OR_AFK_RE.search(mob_source) or is_non_mob_entity(mob_source)):
                mob_source = None
            ikey = _make_key(f"{item_name}|{mob_source or ''}|{area_name or ''}", prefix="item")
            if ikey in seen:
                continue
            seen.add(ikey)

            price_text = strip_ansi(row[idx_price]).strip() if (idx_price is not None and idx_price < len(row) and row[idx_price].strip()) else None
            price_copper: Optional[int] = None
            if price_text:
                m_pc = re.search(r"(\d+)\s*(platinum|plat|gold|silver|copper|gp|sp|cp)\b", price_text, re.IGNORECASE)
                if m_pc:
                    price_copper = normalize_currency_to_copper(int(m_pc.group(1)), m_pc.group(2))
                else:
                    n_only = _safe_int(price_text)
                    if n_only is not None and n_only > 0:
                        price_copper = n_only

            raw_room = strip_ansi(row[idx_vnum]).strip() if (idx_vnum is not None and idx_vnum < len(row)) else ""
            room_vnum = _safe_int(raw_room.lstrip("#")) if raw_room else None
            room_title = None
            if raw_room and room_vnum is not None:
                rem = re.sub(r"#?\d+", "", raw_room).strip(" :-|")
                if rem:
                    room_title = rem
            elif raw_room:
                room_title = raw_room

            id_text = strip_ansi(row[idx_stats]).strip() if (idx_stats is not None and idx_stats < len(row) and row[idx_stats].strip()) else None
            structured: dict[str, Any] = {}
            if id_text:
                m_lvl = re.search(r"(?:lvl|level)\s*[:=]?\s*(\d+)", id_text, re.IGNORECASE)
                if m_lvl:
                    structured["level"] = int(m_lvl.group(1))
                m_slot = re.search(r"(?:slot|wear)\s*[:=]?\s*([a-z_ ]+)", id_text, re.IGNORECASE)
                if m_slot:
                    structured["slot"] = m_slot.group(1).strip().lower()

            items.append(
                {
                    "item_key": ikey,
                    "item_name": item_name,
                    "how_obtained": strip_ansi(row[idx_how]).strip() if (idx_how is not None and idx_how < len(row) and row[idx_how].strip()) else None,
                    "mob_source": mob_source,
                    "area_name": area_name,
                    "room_vnum": room_vnum,
                    "room_title": room_title,
                    "price_text": price_text,
                    "price_copper": price_copper,
                    "loot_count": _safe_int(row[idx_loot]) if (idx_loot is not None and idx_loot < len(row)) else None,
                    "identified_text": id_text,
                    "structured_stats": structured,
                }
            )
    return items


def parse_cartobot_dot_map(dot_text: str, *, default_area: str = "Unknown") -> dict[str, Any]:
    """Parse Graphviz `.dot` area map into room anchors and directed exits."""
    text = str(dot_text or "")
    rooms: dict[int, dict[str, Any]] = {}
    exits: list[dict[str, Any]] = []
    seen_edges: set[tuple[int, str]] = set()

    for nm in _DOT_NODE_RE.finditer(text):
        vnum = _safe_int(nm.group(1))
        if vnum is None or vnum <= 0:
            continue
        attrs = nm.group(2)
        m_lbl = _DOT_LABEL_ATTR_RE.search(attrs)
        label = _html.unescape(m_lbl.group(1)) if m_lbl else f"Room #{vnum}"
        label_clean = re.sub(r"\\n|\n", " ", label).strip()
        label_clean = re.sub(rf"^#?{vnum}\s*[:\-]?\s*", "", label_clean).strip() or f"Room #{vnum}"
        rooms[vnum] = {
            "vnum": vnum,
            "name": label_clean[:120],
            "area": default_area,
            "area_slug": re.sub(r"[^a-z0-9]+", "_", default_area.lower()).strip("_"),
            "flags": "",
            "visits": 0,
            "raw_exits": "",
        }

    for em in _DOT_EDGE_RE.finditer(text):
        fv = _safe_int(em.group(1))
        tv_raw = em.group(2).strip()
        attrs = em.group(3) or ""
        if fv is None or fv <= 0:
            continue
        m_lbl = _DOT_LABEL_ATTR_RE.search(attrs)
        lbl = (m_lbl.group(1) if m_lbl else "").strip()
        d_canon = _canon_dir(re.sub(r"\(.*?\)", "", lbl).strip())
        if not d_canon:
            continue
        is_locked = bool(_LOCKED_PAREN_RE.search(lbl) or "dashed" in attrs.lower())
        is_incomplete = tv_raw == "?"
        tv = None if is_incomplete else _safe_int(tv_raw)
        if (fv, d_canon) in seen_edges:
            continue
        seen_edges.add((fv, d_canon))
        exits.append(
            {
                "from_vnum": fv,
                "direction": d_canon,
                "to_vnum": tv,
                "is_locked": is_locked,
                "is_incomplete": is_incomplete,
                "raw_token": f"{d_canon}:{tv_raw}" + ("(locked)" if is_locked else ""),
            }
        )
    return {"rooms": list(rooms.values()), "exits": exits}


@dataclass
class CartobotSyncConfig:
    enabled: bool = True
    base_url: str = DEFAULT_CARTOBOT_BASE_URL
    interval_sec: float = 1800.0
    timeout_sec: float = 4.0
    max_retries: int = 1
    backoff_base_sec: float = 0.25
    fetch_dot_maps: bool = True
    max_dot_maps: int = 16
    user_agent: str = "DoDBot-CartobotSync/1.0"
    extra_headers: dict[str, str] = field(default_factory=dict)


def _norm_title_area(val: Optional[str]) -> str:
    return re.sub(r"\s+", " ", strip_ansi(str(val or "")).strip().lower())


def _safe_room_list_from_db(db: BotDatabase) -> list[dict[str, Any]]:
    rows = db.conn.execute(
        "SELECT room_key, vnum, title, area, visited, provenance, verification_status FROM rooms"
    ).fetchall()
    return [dict(r) for r in rows]


def reconcile_cartobot_with_local(
    db: BotDatabase,
    *,
    world_intel: Optional[Any] = None,
    inside_savepoint: bool = False,
) -> dict[str, Any]:
    """Reconcile imported Cartobot records against local empirical rooms & exits.

    Never overwrites local `rooms` or `room_exits`, and never marks Cartobot data verified.
    """
    local_rooms = _safe_room_list_from_db(db)
    local_by_vnum: dict[int, list[dict[str, Any]]] = {}
    for lr in local_rooms:
        if lr.get("vnum") is not None:
            local_by_vnum.setdefault(int(lr["vnum"]), []).append(lr)

    local_exits_by_vnum: dict[int, dict[str, dict[str, Any]]] = {}
    exit_rows = db.conn.execute(
        """
        SELECT re.from_room_key, re.direction, re.to_room_key, re.to_vnum, re.verified,
               r_from.vnum AS from_vnum, r_to.vnum AS dest_vnum
        FROM room_exits re
        JOIN rooms r_from ON r_from.room_key = re.from_room_key
        LEFT JOIN rooms r_to ON r_to.room_key = re.to_room_key
        """
    ).fetchall()
    for er in exit_rows:
        fv = er["from_vnum"]
        if fv is None:
            continue
        d_low = str(er["direction"] or "").strip().lower()
        tv = er["to_vnum"] if er["to_vnum"] is not None else er["dest_vnum"]
        local_exits_by_vnum.setdefault(int(fv), {})[d_low] = {
            "from_room_key": er["from_room_key"],
            "to_room_key": er["to_room_key"],
            "to_vnum": int(tv) if tv is not None else None,
            "verified": int(er["verified"] or 0),
        }

    cb_rooms = db.list_cartobot_rooms()
    cb_exits = db.list_cartobot_exits()
    counts = {
        "matching_rooms": 0,
        "missing_local_rooms": 0,
        "title_mismatches": 0,
        "area_mismatches": 0,
        "matching_exits": 0,
        "missing_local_exits": 0,
        "exit_conflicts": 0,
        "incomplete_exits": 0,
    }

    for cr in cb_rooms:
        vnum = int(cr["vnum"])
        c_title = str(cr.get("name") or "").strip()
        c_area = str(cr.get("area") or "").strip()
        matches = local_by_vnum.get(vnum, [])
        if not matches:
            counts["missing_local_rooms"] += 1
            db.conn.execute(
                "UPDATE cartobot_rooms SET reconciled_status = 'cartobot_only' WHERE vnum = ? AND reconciled_status != 'verified_live'",
                (vnum,),
            )
            db.upsert_cartobot_discrepancy(
                discrepancy_id=f"missing_local_room:{vnum}",
                category="missing_local_room",
                vnum=vnum,
                room_key=None,
                direction=None,
                local_value=None,
                cartobot_value=f"{c_title} ({c_area})",
                resolution_status="open",
                commit=False,
            )
            continue

        # Prefer clean, visited, empirical local record over any phantom title artifact
        from dod_bot_pkg.mapper import _is_non_room_interleaved_line

        clean_matches = [
            m for m in matches
            if str(m.get("title") or "").strip() not in ("", "Unknown Room")
            and not _is_non_room_interleaved_line(str(m.get("title") or ""))
        ]
        pool = clean_matches if clean_matches else matches
        best_local = sorted(
            pool,
            key=lambda m: (1 if int(m.get("visited") or 0) == 1 else 0, 1 if m.get("provenance") == "live_observation" else 0),
            reverse=True,
        )[0]
        rk = str(best_local["room_key"])
        l_title = str(best_local.get("title") or "").strip()
        l_area = str(best_local.get("area") or "").strip()

        room_has_conflict = False
        if _norm_title_area(l_title) != _norm_title_area(c_title):
            room_has_conflict = True
            counts["title_mismatches"] += 1
            db.upsert_cartobot_discrepancy(
                discrepancy_id=f"title_mismatch:{vnum}",
                category="title_mismatch",
                vnum=vnum,
                room_key=rk,
                local_value=l_title,
                cartobot_value=c_title,
                resolution_status="open",
                commit=False,
            )
        if _norm_title_area(l_area) != _norm_title_area(c_area):
            room_has_conflict = True
            counts["area_mismatches"] += 1
            db.upsert_cartobot_discrepancy(
                discrepancy_id=f"area_mismatch:{vnum}",
                category="area_mismatch",
                vnum=vnum,
                room_key=rk,
                local_value=l_area,
                cartobot_value=c_area,
                resolution_status="open",
                commit=False,
            )
        if not room_has_conflict:
            counts["matching_rooms"] += 1
            if int(best_local.get("visited") or 0) == 1:
                db.conn.execute(
                    "UPDATE cartobot_rooms SET reconciled_status = 'matched_local' WHERE vnum = ? AND reconciled_status != 'verified_live'",
                    (vnum,),
                )

    for ce in cb_exits:
        fv = int(ce["from_vnum"])
        d_low = str(ce["direction"] or "").strip().lower()
        c_tv = int(ce["to_vnum"]) if ce.get("to_vnum") is not None else None
        is_inc = bool(int(ce.get("is_incomplete") or 0) == 1)
        is_locked = bool(int(ce.get("is_locked") or 0) == 1)

        if is_inc or is_locked:
            counts["incomplete_exits"] += 1
            db.upsert_cartobot_discrepancy(
                discrepancy_id=f"incomplete_exit:{fv}:{d_low}",
                category="incomplete_exit",
                vnum=fv,
                direction=d_low,
                local_value=None,
                cartobot_value=str(ce.get("raw_token") or "?"),
                resolution_status="open",
                commit=False,
            )

        local_edge = local_exits_by_vnum.get(fv, {}).get(d_low)
        if local_edge is None:
            if c_tv is not None:
                counts["missing_local_exits"] += 1
                db.upsert_cartobot_discrepancy(
                    discrepancy_id=f"missing_local_exit:{fv}:{d_low}",
                    category="missing_local_exit",
                    vnum=fv,
                    direction=d_low,
                    local_value=None,
                    cartobot_value=f"#{c_tv}",
                    resolution_status="open",
                    commit=False,
                )
            continue

        l_tv = local_edge.get("to_vnum")
        if c_tv is not None and l_tv is not None and int(c_tv) != int(l_tv):
            counts["exit_conflicts"] += 1
            db.conn.execute(
                "UPDATE cartobot_exits SET conflict_status = 'conflict' WHERE from_vnum = ? AND direction = ? AND local_verified = 0",
                (fv, d_low),
            )
            db.upsert_cartobot_discrepancy(
                discrepancy_id=f"exit_conflict:{fv}:{d_low}",
                category="exit_conflict",
                vnum=fv,
                room_key=local_edge.get("from_room_key"),
                direction=d_low,
                local_value=f"#{l_tv}",
                cartobot_value=f"#{c_tv}",
                resolution_status="open",
                commit=False,
            )
        elif c_tv is not None and l_tv is not None and int(c_tv) == int(l_tv):
            counts["matching_exits"] += 1
            new_status = "verified_match" if int(local_edge.get("verified") or 0) == 1 else "matched_local"
            db.conn.execute(
                "UPDATE cartobot_exits SET conflict_status = ? WHERE from_vnum = ? AND direction = ? AND local_verified = 0",
                (new_status, fv, d_low),
            )

    if world_intel is not None and hasattr(world_intel, "sync_from_cartobot_tables"):
        try:
            world_intel.sync_from_cartobot_tables()
        except Exception as exc:
            logger.debug("Skipping world_intel sync from cartobot tables (%s)", exc)

    if not inside_savepoint:
        db.conn.commit()
    db.invalidate_edges_cache()
    return counts


def import_cartobot_web_snapshot(
    db: BotDatabase,
    snapshot_data: dict[str, Any],
    *,
    base_url: str = DEFAULT_CARTOBOT_BASE_URL,
    snapshot_id: Optional[str] = None,
    content_sha256: Optional[str] = None,
    etags: Optional[dict[str, str]] = None,
    source_state_ts: Optional[str] = None,
    world_intel: Optional[Any] = None,
    _inject_failure_after_areas: bool = False,
) -> dict[str, Any]:
    """Atomically import a parsed Cartobot web snapshot inside a SQLite SAVEPOINT.

    If any step fails mid-import, the SAVEPOINT rolls back cleanly without
    corrupting `cartobot_*` or local empirical tables.
    """
    payload_bytes = json.dumps(snapshot_data, sort_keys=True, default=str).encode("utf-8")
    digest = content_sha256 or hashlib.sha256(payload_bytes).hexdigest()
    snap_id = snapshot_id or f"cbweb:{digest[:16]}:{int(time.time())}"

    areas = list(snapshot_data.get("areas") or [])
    rooms = list(snapshot_data.get("rooms") or [])
    exits = list(snapshot_data.get("exits") or [])
    mobs = list(snapshot_data.get("mobs") or [])
    items = list(snapshot_data.get("items") or [])
    passages = list(snapshot_data.get("passages") or [])

    sp_name = "cartobot_web_import"
    db.conn.execute(f"SAVEPOINT {sp_name}")
    try:
        for ar in areas:
            a_name = str(ar.get("area") or "").strip()
            if not a_name:
                continue
            raw_danger = int(ar.get("danger_rooms") or 0)
            danger_rooms = 0 if is_town_of_blackmoor(a_name) else max(0, raw_danger)
            db.upsert_cartobot_area(
                area=a_name,
                slug=ar.get("slug"),
                vnum_min=ar.get("vnum_min"),
                vnum_max=ar.get("vnum_max"),
                room_count=int(ar.get("room_count") or 0),
                unexplored_exits=int(ar.get("unexplored_exits") or 0),
                danger_rooms=danger_rooms,
                status_text=str(ar.get("status_text") or ""),
                dot_url=ar.get("dot_url"),
                html_url=ar.get("html_url"),
                snapshot_id=snap_id,
                commit=False,
            )

        if _inject_failure_after_areas:
            raise RuntimeError("Injected mid-import failure for SAVEPOINT rollback test")

        for rm in rooms:
            vnum = _safe_int(rm.get("vnum"))
            if vnum is None or vnum <= 0:
                continue
            r_area = str(rm.get("area") or "Unknown").strip()
            flags = sanitize_cartobot_room_flags(r_area, str(rm.get("flags") or ""))
            db.upsert_cartobot_room(
                vnum=vnum,
                name=str(rm.get("name") or f"Room #{vnum}").strip(),
                area=r_area,
                area_slug=rm.get("area_slug"),
                flags=flags,
                visits=max(0, int(rm.get("visits") or 0)),
                raw_exits=str(rm.get("raw_exits") or ""),
                snapshot_id=snap_id,
                reconciled_status="cartobot_only",
                commit=False,
            )

        for ex in exits:
            fv = _safe_int(ex.get("from_vnum"))
            d_canon = _canon_dir(str(ex.get("direction") or ""))
            if fv is None or not d_canon:
                continue
            tv = _safe_int(ex.get("to_vnum")) if ex.get("to_vnum") is not None else None
            db.upsert_cartobot_exit(
                from_vnum=fv,
                direction=d_canon,
                to_vnum=tv,
                is_locked=bool(ex.get("is_locked")),
                is_incomplete=bool(ex.get("is_incomplete") or tv is None),
                raw_token=str(ex.get("raw_token") or ""),
                conflict_status="unverified",
                local_verified=False,
                commit=False,
            )

        for mb in mobs:
            mline = str(mb.get("mob_line") or "").strip()
            if not mline or is_non_mob_entity(mline):
                continue
            mkey = str(mb.get("mob_key") or _make_key(mline, prefix="mob"))
            db.upsert_cartobot_mob(
                mob_key=mkey,
                mob_line=mline,
                keyword=mb.get("keyword"),
                kill_level=mb.get("kill_level"),
                wins=max(0, int(mb.get("wins") or 0)),
                flees=max(0, int(mb.get("flees") or 0)),
                deaths=max(0, int(mb.get("deaths") or 0)),
                notes=str(mb.get("notes") or ""),
                guessed_areas=list(mb.get("guessed_areas") or []),
                snapshot_id=snap_id,
                commit=False,
            )

        for it in items:
            iname = str(it.get("item_name") or "").strip()
            if not iname:
                continue
            ikey = str(it.get("item_key") or _make_key(iname, prefix="item"))
            db.upsert_cartobot_item(
                item_key=ikey,
                item_name=iname,
                how_obtained=it.get("how_obtained"),
                mob_source=it.get("mob_source"),
                area_name=it.get("area_name"),
                room_vnum=it.get("room_vnum"),
                room_title=it.get("room_title"),
                price_text=it.get("price_text"),
                price_copper=it.get("price_copper"),
                loot_count=it.get("loot_count"),
                identified_text=it.get("identified_text"),
                structured_stats=it.get("structured_stats") or {},
                snapshot_id=snap_id,
                commit=False,
            )

        for ps in passages:
            dest = str(ps.get("destination") or "").strip()
            if not dest:
                continue
            pkey = str(ps.get("passage_key") or _make_key(dest, prefix="passage"))
            db.upsert_cartobot_passage(
                passage_key=pkey,
                destination=dest,
                price_text=ps.get("price_text"),
                npc_name=ps.get("npc_name"),
                from_vnum=ps.get("from_vnum"),
                taken_flag=bool(ps.get("taken_flag")),
                snapshot_id=snap_id,
                commit=False,
            )

        recon = reconcile_cartobot_with_local(
            db, world_intel=world_intel, inside_savepoint=True
        )
        db.conn.execute(f"RELEASE SAVEPOINT {sp_name}")
        db.conn.commit()
    except Exception:
        db.conn.execute(f"ROLLBACK TO SAVEPOINT {sp_name}")
        db.conn.execute(f"RELEASE SAVEPOINT {sp_name}")
        db.invalidate_edges_cache()
        raise

    stats = {
        "areas": len(areas),
        "rooms": len(rooms),
        "exits": len(exits),
        "mobs": len([m for m in mobs if m.get("mob_line") and not is_non_mob_entity(str(m.get("mob_line")))]),
        "items": len(items),
        "passages": len(passages),
        "reconciliation": recon,
    }
    snap_row = db.record_cartobot_snapshot(
        snap_id,
        base_url=base_url,
        content_sha256=digest,
        status="ok",
        source_state_ts=source_state_ts,
        etags=etags,
        stats=stats,
        error=None,
    )
    db.invalidate_edges_cache()
    return {
        "status": "ok",
        "snapshot_id": snap_id,
        "snapshot": snap_row,
        "stats": stats,
        "reconciliation": recon,
    }


def get_cartobot_area_intelligence(
    db: BotDatabase, area_name: Optional[str] = None
) -> dict[str, Any]:
    """Return offline-available intelligence summary from persisted Cartobot tables."""
    areas = db.list_cartobot_areas()
    rooms = db.list_cartobot_rooms(area=area_name)
    mobs = db.list_cartobot_mobs()
    items = db.list_cartobot_items(area_name=area_name)
    passages = db.list_cartobot_passages()

    # Enrich the established Cartobot intelligence view with the exact dated archive
    # telemetry. These fields remain source-labelled observations, never live mechanics.
    archive_tables = {
        str(row["name"])
        for row in db.conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    }
    if "cartobot_repository_records" in archive_tables:
        death_vnums: set[int] = set()
        visit_counts: dict[int, int] = {}
        danger_flags: dict[int, str] = {}
        for row in db.conn.execute(
            "SELECT dataset, record_json FROM cartobot_repository_records "
            "WHERE dataset IN ('death_rooms', 'rooms')"
        ).fetchall():
            try:
                payload = json.loads(row["record_json"] or "{}")
            except (TypeError, ValueError):
                continue
            vnum = _safe_int(payload.get("vnum"))
            if vnum is None:
                continue
            if row["dataset"] == "death_rooms":
                death_vnums.add(vnum)
            else:
                visit_counts[vnum] = max(0, _safe_int(payload.get("visits"), 0) or 0)
                danger_flags[vnum] = str(payload.get("flags") or "")
        for room in rooms:
            vnum = int(room.get("vnum") or 0)
            room["archive_death_room"] = vnum in death_vnums
            room["archive_visit_count"] = visit_counts.get(vnum)
            room["archive_source_flags"] = danger_flags.get(vnum, "")
            room["archive_telemetry_provenance"] = "cartobot_dashboard_snapshot_2026-12-28"
    repository_map_assets: list[dict[str, Any]] = []
    if "cartobot_repository_map_assets" in archive_tables:
        sql = (
            "SELECT asset_path, asset_type, area_slug, source_url, panel, heading, "
            "content_sha256, byte_size FROM cartobot_repository_map_assets"
        )
        params: tuple[Any, ...] = ()
        if area_name:
            slug = re.sub(r"[^a-z0-9]+", "_", area_name.lower()).strip("_")
            sql += " WHERE area_slug=?"
            params = (slug,)
        sql += " ORDER BY asset_path"
        repository_map_assets = [dict(row) for row in db.conn.execute(sql, params).fetchall()]

    if area_name:
        alow = area_name.strip().lower()
        areas = [a for a in areas if str(a.get("area") or "").strip().lower() == alow]
        mobs = [
            m for m in mobs
            if any(str(g).strip().lower() == alow for g in (m.get("guessed_areas") or []))
        ]

    vnums = {int(r["vnum"]) for r in rooms}
    exits = [
        e for e in db.list_cartobot_exits()
        if (not area_name) or int(e["from_vnum"]) in vnums
    ]
    discrepancies = [
        d for d in db.list_cartobot_discrepancies(limit=500)
        if (not area_name) or (d.get("vnum") is not None and int(d["vnum"]) in vnums)
    ]
    return {
        "area_name": area_name,
        "areas": areas,
        "rooms": rooms,
        "exits": exits,
        "mobs": mobs,
        "items": items,
        "passages": passages,
        "discrepancies": discrepancies,
        "repository_map_assets": repository_map_assets,
        "historical_dashboard_snapshot": db.get_kv("cartobot_repository_dashboard"),
        "latest_snapshot": db.get_latest_cartobot_snapshot(),
    }


def load_cartobot_web_cache(db: BotDatabase) -> dict[str, Any]:
    """Load persisted Cartobot web snapshot summary safely without any network I/O."""
    summary = db.get_cartobot_world_summary()
    latest = summary.get("latest_snapshot")
    return {
        "cached": bool(summary["counts"].get("cartobot_rooms", 0) > 0 or summary["counts"].get("cartobot_areas", 0) > 0),
        "latest_snapshot": latest,
        "counts": summary["counts"],
        "discrepancies_by_category": summary["discrepancies_by_category"],
    }


FetcherFn = Callable[[str, dict[str, str], float], tuple[int, dict[str, str], str]]


def _default_urllib_fetcher(
    url: str, headers: dict[str, str], timeout_sec: float
) -> tuple[int, dict[str, str], str]:
    req = urllib.request.Request(url, headers=headers, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=max(0.2, float(timeout_sec))) as resp:
            status = int(getattr(resp, "status", 200) or 200)
            resp_headers = {str(k).lower(): str(v) for k, v in resp.headers.items()}
            body = resp.read().decode("utf-8", errors="replace")
            return status, resp_headers, body
    except urllib.error.HTTPError as he:
        resp_headers = {str(k).lower(): str(v) for k, v in (he.headers.items() if he.headers else [])}
        try:
            body = he.read().decode("utf-8", errors="replace")
        except Exception:
            body = ""
        return int(he.code), resp_headers, body


class CartobotSyncManager:
    """Optional, fault-isolated HTTP sync controller for Cartobot web map/entity pages.

    Safe to call at startup or periodically: never raises out of `sync_now` or
    `sync_if_due`, and never delays or blocks gameplay when offline or disabled.
    """

    def __init__(
        self,
        db: BotDatabase,
        config: Optional[CartobotSyncConfig] = None,
        *,
        fetcher: Optional[FetcherFn] = None,
        clock: Optional[Callable[[], float]] = None,
        world_intel: Optional[Any] = None,
    ) -> None:
        self.db = db
        self.config = config or CartobotSyncConfig()
        self._fetcher: FetcherFn = fetcher or _default_urllib_fetcher
        self._clock = clock or time.monotonic
        self._world_intel = world_intel
        self._last_sync_mono: float = -1e9
        self._last_result: Optional[dict[str, Any]] = None

    def _fetch_one(
        self, url: str, etag: Optional[str] = None
    ) -> dict[str, Any]:
        headers = {
            "User-Agent": self.config.user_agent,
            "Accept": "text/html,text/plain,*/*",
            **dict(self.config.extra_headers or {}),
        }
        if etag:
            headers["If-None-Match"] = etag

        attempts = max(1, int(self.config.max_retries) + 1)
        last_err = ""
        last_status = 0
        for attempt in range(attempts):
            try:
                status, resp_headers, body = self._fetcher(url, headers, float(self.config.timeout_sec))
                last_status = int(status)
                if status == 304:
                    return {"outcome": "unchanged", "status_code": 304, "etag": resp_headers.get("etag") or etag, "body": ""}
                if status == 429:
                    last_err = "http_429_rate_limited"
                    return {"outcome": "rate_limited", "status_code": 429, "error": last_err, "body": body}
                if 200 <= status < 300:
                    return {"outcome": "ok", "status_code": status, "etag": resp_headers.get("etag"), "body": body}
                last_err = f"http_{status}"
                if status < 500:
                    return {"outcome": "http_error", "status_code": status, "error": last_err, "body": body}
            except (urllib.error.URLError, TimeoutError, socket.timeout, OSError) as exc:
                last_err = str(exc) or exc.__class__.__name__
            except Exception as exc:
                last_err = str(exc) or exc.__class__.__name__

            if attempt + 1 < attempts and float(self.config.backoff_base_sec) > 0:
                try:
                    time.sleep(float(self.config.backoff_base_sec) * (attempt + 1))
                except Exception:
                    pass

        if last_status >= 500:
            return {"outcome": "http_error", "status_code": last_status, "error": last_err}
        return {"outcome": "offline", "status_code": last_status, "error": last_err or "network_error"}

    def sync_now(self, *, force: bool = False) -> dict[str, Any]:
        """Synchronize remote Cartobot HTML/DOT pages if enabled; never raises on failures."""
        if not self.config.enabled:
            res = {"status": "disabled", "ok": False, "imported": False, "error": "cartobot_sync_disabled"}
            self._last_result = res
            return res

        now_m = float(self._clock())
        if (not force) and (now_m - self._last_sync_mono) < float(self.config.interval_sec):
            cached = load_cartobot_web_cache(self.db)
            return {
                "status": "unchanged",
                "ok": True,
                "imported": False,
                "reason": "interval_not_elapsed",
                "cache": cached,
            }
        self._last_sync_mono = now_m

        base = str(self.config.base_url or DEFAULT_CARTOBOT_BASE_URL).rstrip("/")
        prev_snap = self.db.get_latest_cartobot_snapshot(ok_only=True) or {}
        prev_etags: dict[str, str] = dict(prev_snap.get("etags") or {})
        prev_sha = str(prev_snap.get("content_sha256") or "")

        pages = ("index.html", "areas.html", "vnums.html", "mobs.html", "items.html")
        fetched_bodies: dict[str, str] = {}
        new_etags: dict[str, str] = dict(prev_etags)
        all_unchanged = True
        errors: list[tuple[str, str, str]] = []  # (page, outcome, error)

        for pg in pages:
            url = f"{base}/{pg}"
            fr = self._fetch_one(url, etag=prev_etags.get(pg))
            out = fr.get("outcome")
            if out == "unchanged":
                continue
            all_unchanged = False
            if out == "ok":
                fetched_bodies[pg] = str(fr.get("body") or "")
                if fr.get("etag"):
                    new_etags[pg] = str(fr["etag"])
            else:
                errors.append((pg, str(out), str(fr.get("error") or out)))

        # If every page returned 304 Not Modified, record nothing new and return unchanged
        if all_unchanged and not fetched_bodies and prev_snap:
            res = {
                "status": "unchanged",
                "ok": True,
                "imported": False,
                "reason": "http_304_not_modified",
                "etags": new_etags,
                "content_sha256": prev_sha,
            }
            self._last_result = res
            return res

        # If nothing fetched at all (e.g. site offline, DNS down, 429, 500) -> fail cleanly
        if not fetched_bodies:
            primary_status = "offline"
            if any(o == "rate_limited" for _, o, _ in errors):
                primary_status = "rate_limited"
            elif any(o == "http_error" for _, o, _ in errors):
                primary_status = "http_error"
            err_msg = "; ".join(f"{pg}:{e}" for pg, _, e in errors[:3]) or primary_status
            try:
                self.db.record_cartobot_snapshot(
                    f"cbweb:{primary_status}:{int(time.time())}",
                    base_url=base,
                    content_sha256=prev_sha or "none",
                    status=primary_status,
                    etags=new_etags,
                    error=err_msg[:400],
                )
            except Exception:
                pass
            res = {
                "status": primary_status,
                "ok": False,
                "imported": False,
                "error": err_msg,
                "cache": load_cartobot_web_cache(self.db),
            }
            self._last_result = res
            return res

        # Parse fetched HTML defensively (malformed HTML -> partial tolerant or parse_error)
        try:
            idx_data = parse_cartobot_index_html(fetched_bodies.get("index.html", "")) if "index.html" in fetched_bodies else {"dot_urls": [], "source_state_ts": None}
            areas_list = parse_cartobot_areas_html(fetched_bodies.get("areas.html", "") or fetched_bodies.get("index.html", ""))
            vnums_data = parse_cartobot_vnums_html(fetched_bodies.get("vnums.html", "")) if "vnums.html" in fetched_bodies else {"rooms": [], "exits": []}
            mobs_list = parse_cartobot_mobs_html(fetched_bodies.get("mobs.html", "")) if "mobs.html" in fetched_bodies else []
            items_list = parse_cartobot_items_html(fetched_bodies.get("items.html", "")) if "items.html" in fetched_bodies else []

            # Optionally fetch `.dot` maps discovered in index/areas
            dot_candidates: list[tuple[str, str]] = []
            seen_dot: set[str] = set()
            for ar in areas_list:
                durl = ar.get("dot_url")
                if durl and durl not in seen_dot:
                    seen_dot.add(durl)
                    dot_candidates.append((durl, ar["area"]))
            for durl in idx_data.get("dot_urls") or []:
                if durl not in seen_dot:
                    seen_dot.add(durl)
                    dot_candidates.append((durl, durl.rsplit("/", 1)[-1].rsplit(".", 1)[0]))

            dot_rooms_by_vnum: dict[int, dict[str, Any]] = {int(r["vnum"]): r for r in vnums_data["rooms"]}
            dot_exit_seen: set[tuple[int, str]] = {(int(e["from_vnum"]), str(e["direction"])) for e in vnums_data["exits"]}

            if self.config.fetch_dot_maps and dot_candidates:
                for durl, d_area in dot_candidates[: max(0, int(self.config.max_dot_maps))]:
                    full_dot_url = urllib.parse.urljoin(base + "/", durl.lstrip("/"))
                    dfr = self._fetch_one(full_dot_url, etag=prev_etags.get(durl))
                    if dfr.get("outcome") == "ok" and dfr.get("body"):
                        if dfr.get("etag"):
                            new_etags[durl] = str(dfr["etag"])
                        dparsed = parse_cartobot_dot_map(str(dfr["body"]), default_area=str(d_area))
                        for dr in dparsed["rooms"]:
                            dot_rooms_by_vnum.setdefault(int(dr["vnum"]), dr)
                        for de in dparsed["exits"]:
                            k = (int(de["from_vnum"]), str(de["direction"]))
                            if k not in dot_exit_seen:
                                dot_exit_seen.add(k)
                                vnums_data["exits"].append(de)

            merged_rooms = list(dot_rooms_by_vnum.values())
            merged_exits = list(vnums_data["exits"])

            # Detect completely garbled HTML with zero extracted entities from non-empty pages
            total_extracted = len(areas_list) + len(merged_rooms) + len(merged_exits) + len(mobs_list) + len(items_list)
            nonempty_pages = sum(1 for b in fetched_bodies.values() if b and b.strip())
            if total_extracted == 0 and nonempty_pages > 0:
                res = {
                    "status": "parse_error",
                    "ok": False,
                    "imported": False,
                    "error": "zero_entities_extracted_from_html",
                    "fetched_pages": sorted(fetched_bodies.keys()),
                }
                self._last_result = res
                return res

            snapshot_payload = {
                "areas": areas_list,
                "rooms": merged_rooms,
                "exits": merged_exits,
                "mobs": mobs_list,
                "items": items_list,
                "passages": [],
            }
            content_sha = hashlib.sha256(
                json.dumps(snapshot_payload, sort_keys=True).encode("utf-8")
            ).hexdigest()

            if (not force) and prev_sha and content_sha == prev_sha:
                res = {
                    "status": "unchanged",
                    "ok": True,
                    "imported": False,
                    "reason": "content_sha256_unchanged",
                    "content_sha256": content_sha,
                    "etags": new_etags,
                }
                self._last_result = res
                return res

            imp_res = import_cartobot_web_snapshot(
                self.db,
                snapshot_payload,
                base_url=base,
                content_sha256=content_sha,
                etags=new_etags,
                source_state_ts=idx_data.get("source_state_ts"),
                world_intel=self._world_intel,
            )
            res = {
                "status": "ok",
                "ok": True,
                "imported": True,
                "content_sha256": content_sha,
                "etags": new_etags,
                "warnings": [f"{pg}:{e}" for pg, _, e in errors],
                **imp_res,
            }
            self._last_result = res
            return res
        except Exception as exc:
            logger.debug("Cartobot web sync parse/import failed safely: %s", exc)
            try:
                self.db.record_cartobot_snapshot(
                    f"cbweb:parse_error:{int(time.time())}",
                    base_url=base,
                    content_sha256=prev_sha or "none",
                    status="parse_error",
                    etags=new_etags,
                    error=str(exc)[:400],
                )
            except Exception:
                pass
            res = {
                "status": "parse_error",
                "ok": False,
                "imported": False,
                "error": str(exc),
                "cache": load_cartobot_web_cache(self.db),
            }
            self._last_result = res
            return res

    def sync_if_due(self, *, force: bool = False) -> dict[str, Any]:
        return self.sync_now(force=force)
