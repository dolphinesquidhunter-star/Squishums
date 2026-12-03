"""Strict fact-based parser for Dawn of Demise (SMAUG-based MUD).

Ground Rule 1: Never invent game mechanics, commands, or routes.
Any line not matched by verified formats is emitted as kind='unknown'
and persisted to the SQLite `unknown_lines` table for inspection.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Optional

ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07]*\x07")

# 1. Default Normal Prompt:
# [41/41hp 58/129m 220/220mv Room: <#1716> ] >
NORMAL_PROMPT_RE = re.compile(
    r"^\[(\d+)/(\d+)hp (\d+)/(\d+)(m|bp|psi) (\d+)/(\d+)mv Room: <#(\d+)> \] >\s*$"
)

# 2. Default Combat Prompt:
# <4209/4209hp 110/110bp 1218mv 1470457881/29542119 -861 >[dusk]
COMBAT_PROMPT_RE = re.compile(
    r"^<(\d+)/(\d+)hp (\d+)/(\d+)(m|bp|psi) (\d+)mv (\d+)/(\d+) (-?\d+) >\[([^\]]+)\]\s*$"
)

# 3. Standardized Bot Prompts (Ground Rule 10):
BOT_PROMPT_RE = re.compile(
    r"^\[BOT\|(\d+)/(\d+)hp (\d+)/(\d+)m (\d+)/(\d+)bp (\d+)/(\d+)mv (-?\d+) (\d+)/(\d+) ([^\s]+) Room:<#(\d+)>\] >\s*$"
)
BOT_FPROMPT_RE = re.compile(
    r"^<BOTF\|(\d+)/(\d+)hp (\d+)/(\d+)m (\d+)/(\d+)bp (\d+)/(\d+)mv (-?\d+) (\d+)/(\d+) ([^\s]+) Room:<#(\d+)> Opp:(.*)>\s*$"
)

# 4. hlist output (Task 1 exact regex ^\s*(\d+)\s+(.+)$):
HLIST_HEADER_RE = re.compile(r"^Help Topics in level range (\d+) to (\d+):$")
HLIST_ENTRY_START_RE = re.compile(r"^\s*(\d+)\s+(.+)$")
KEYWORD_TOKEN_RE = re.compile(r"'([^']+)'|(\S+)")

# 5. slist <class> output (Task 2):
SLIST_ENTRY_RE = re.compile(
    r"(Spell|Skill|Weapon|Tongue)\s+(\d+):\s+(.+?)\s*\((\d+)%\)"
)

# 6. help class numbered entries (0-12):
HELP_CLASS_LINE_RE = re.compile(r"^\s*(\d{1,2})\s+([A-Za-z][A-Za-z\-']+)")

# 7. Hunger warnings:
HUNGER_LINES = {
    "You are a mite peckish.": 1,
    "You are really hungry.": 2,
}

# 8. Combat lines seen in user output:
OUTGOING_SMITE_RE = re.compile(
    r"^Your (.+?) (\*{2,4}\s+[A-Z]+\s+\*{2,4}) (.+?)[!.]?$"
)
OUTGOING_HIT_RE = re.compile(
    r"^Your (.+?) ([A-Za-z]+) (.+?)[!.]?$"
)
INCOMING_HIT_RE = re.compile(
    r"^(.+?)'s (.+?) ([a-zA-Z]+) you[.!]$"
)
AVOIDANCE_RE = re.compile(
    r"^You (dodge|parry) (.+?)'s attack\.$"
)
MOB_DEAD_RE = re.compile(r"^(.+?) is DEAD!!$")
XP_RE = re.compile(r"^You receive (\d+) experience points\.$")
CORPSE_LOOT_RE = re.compile(
    r"^You get (\d+) ([a-zA-Z ]+?) from the corpse of (.+?)\.$"
)
CORPSE_HOLDS_RE = re.compile(r"^the corpse of (.+?) holds:\s*(.+)\.$")
MOB_FLOAT_ARRIVAL_RE = re.compile(
    r"^(.+?) floats (up|down|in from the (?:north|south|east|west|northeast|northwest|southeast|southwest|up|down))\.$"
)
CONDITION_RE = re.compile(
    r"^(.+?) (is slightly scratched|has some cuts|is DYING)\.$"
)


def strip_ansi(text: str) -> str:
    """Remove ANSI escape sequences and carriage returns."""
    return ANSI_RE.sub("", text).replace("\r", "")


def extract_keywords(keyword_str: str) -> list[str]:
    """Split hlist keyword text preserving single-quoted multi-word keywords."""
    tokens: list[str] = []
    for m in KEYWORD_TOKEN_RE.finditer(keyword_str):
        tokens.append(m.group(1) if m.group(1) is not None else m.group(2))
    return tokens


def parse_hlist_block(lines: list[str]) -> tuple[Optional[tuple[int, int]], list[dict[str, Any]], list[str]]:
    """Parse a complete captured hlist output block.

    Returns (level_range, entries, unknown_lines).
    Each entry is keyed by its first keyword (primary_keyword) and contains all aliases.
    """
    level_range: Optional[tuple[int, int]] = None
    entries: list[dict[str, Any]] = []
    unknown: list[str] = []
    pending: Optional[dict[str, Any]] = None

    def flush() -> None:
        nonlocal pending
        if pending is None:
            return
        kw_raw = " ".join(pending["parts"]).strip()
        tokens = extract_keywords(kw_raw)
        if tokens:
            entries.append(
                {
                    "min_level": pending["min_level"],
                    "primary_keyword": tokens[0],
                    "aliases": tokens,
                    "keywords_raw": kw_raw,
                }
            )
        pending = None

    for raw in lines:
        s = strip_ansi(raw).rstrip()
        if not s.strip():
            continue
        m_hdr = HLIST_HEADER_RE.match(s.strip())
        if m_hdr:
            flush()
            level_range = (int(m_hdr.group(1)), int(m_hdr.group(2)))
            continue
        m_entry = HLIST_ENTRY_START_RE.match(s)
        if m_entry:
            flush()
            pending = {
                "min_level": int(m_entry.group(1)),
                "parts": [m_entry.group(2).strip()],
            }
            continue
        if pending is not None:
            pending["parts"].append(s.strip())
        else:
            unknown.append(s.strip())

    flush()
    return level_range, entries, unknown


def parse_slist_block(class_name: str, lines: list[str]) -> tuple[list[dict[str, Any]], list[str]]:
    """Parse a complete captured `slist <class>` block, handling wrapped lines."""
    plain_lines = [strip_ansi(l).strip() for l in lines if strip_ansi(l).strip()]
    joined = " ".join(plain_lines)
    entries: list[dict[str, Any]] = []
    matched_spans: list[tuple[int, int]] = []

    for m in SLIST_ENTRY_RE.finditer(joined):
        matched_spans.append((m.start(), m.end()))
        entries.append(
            {
                "class": class_name,
                "type": m.group(1),
                "level": int(m.group(2)),
                "name": m.group(3).strip(),
                "adept_pct": int(m.group(4)),
            }
        )

    if not entries:
        return [], plain_lines

    # Collect any non-empty fragments outside matched spans (e.g. headers or errors)
    unknown: list[str] = []
    cursor = 0
    for start, end in matched_spans:
        chunk = joined[cursor:start].strip()
        if chunk:
            unknown.append(chunk)
        cursor = end
    tail = joined[cursor:].strip()
    if tail:
        unknown.append(tail)

    return entries, unknown


def parse_help_class_block(lines: list[str]) -> list[tuple[int, str]]:
    """Extract numbered classes (0-12) from `help class` output."""
    found: list[tuple[int, str]] = []
    seen_names: set[str] = set()
    for raw in lines:
        s = strip_ansi(raw)
        for m in re.finditer(r"(?:^|\s)(\d{1,2})\s+([A-Za-z][A-Za-z\-']+)", s):
            idx = int(m.group(1))
            name = m.group(2).strip()
            if 0 <= idx <= 12 and name.lower() not in seen_names:
                seen_names.add(name.lower())
                found.append((idx, name))
    return found


def parse_socials_headers(lines: list[str]) -> tuple[list[str], list[str]]:
    """Parse `socials` multi-column table into header names only (no detail crawl)."""
    socials: list[str] = []
    unknown: list[str] = []
    for raw in lines:
        s = strip_ansi(raw).strip()
        if not s:
            continue
        # Typical SMAUG socials output is columns of single-word lowercase commands
        tokens = s.split()
        if tokens and all(re.match(r"^[a-z][a-z0-9_-]{1,20}$", t) for t in tokens):
            socials.extend(tokens)
        else:
            unknown.append(s)
    return socials, unknown


@dataclass
class ParsedEvent:
    kind: str
    plain: str
    raw_ansi: str
    data: dict[str, Any] = field(default_factory=dict)


class StreamParser:
    """Stateful line-stream parser supporting wrapped hlist and slist blocks."""

    def __init__(self) -> None:
        self.mode: str = "normal"  # 'normal' | 'hlist' | 'slist'
        self.hlist_range: Optional[tuple[int, int]] = None
        self._hlist_pending: Optional[dict[str, Any]] = None
        self._slist_class: Optional[str] = None
        self._slist_buffer: str = ""

    def set_slist_context(self, class_name: str) -> None:
        self.flush_pending()
        self.mode = "slist"
        self._slist_class = class_name
        self._slist_buffer = ""

    def flush_pending(self) -> list[ParsedEvent]:
        events: list[ParsedEvent] = []
        if self._hlist_pending is not None:
            kw_str = " ".join(self._hlist_pending["parts"]).strip()
            tokens = extract_keywords(kw_str)
            events.append(
                ParsedEvent(
                    kind="hlist_entry",
                    plain=kw_str,
                    raw_ansi=self._hlist_pending["raw_ansi"],
                    data={
                        "min_level": self._hlist_pending["min_level"],
                        "keywords": kw_str,
                        "primary_keyword": tokens[0] if tokens else kw_str,
                        "keyword_list": tokens,
                        "range": self.hlist_range,
                    },
                )
            )
            self._hlist_pending = None
        if self._slist_buffer.strip():
            events.extend(self._drain_slist_buffer(force=True))
        return events

    def _drain_slist_buffer(self, force: bool = False) -> list[ParsedEvent]:
        events: list[ParsedEvent] = []
        matches = list(SLIST_ENTRY_RE.finditer(self._slist_buffer))
        if not matches:
            if force and self._slist_buffer.strip():
                leftover = self._slist_buffer.strip()
                self._slist_buffer = ""
                events.append(
                    ParsedEvent(
                        kind="unknown",
                        plain=leftover,
                        raw_ansi=leftover,
                        data={"reason": "unparsed_slist_fragment"},
                    )
                )
            return events

        consumed_end = 0
        for idx, m in enumerate(matches):
            is_last = idx == len(matches) - 1
            if is_last and not force and not self._slist_buffer.rstrip().endswith(")"):
                break
            events.append(
                ParsedEvent(
                    kind="slist_entry",
                    plain=m.group(0),
                    raw_ansi=m.group(0),
                    data={
                        "class_name": self._slist_class or "Unknown",
                        "entry_type": m.group(1),
                        "min_level": int(m.group(2)),
                        "name": m.group(3).strip(),
                        "learned_pct": int(m.group(4)),
                    },
                )
            )
            consumed_end = m.end()

        self._slist_buffer = self._slist_buffer[consumed_end:].lstrip()
        return events

    def try_parse_prompt(self, plain: str, raw_ansi: str) -> Optional[ParsedEvent]:
        s = plain.strip()

        m = BOT_PROMPT_RE.match(s)
        if m:
            return ParsedEvent(
                kind="prompt_standard",
                plain=s,
                raw_ansi=raw_ansi,
                data={
                    "format": "bot_standard",
                    "in_combat": False,
                    "hp_cur": int(m.group(1)),
                    "hp_max": int(m.group(2)),
                    "mana_cur": int(m.group(3)),
                    "mana_max": int(m.group(4)),
                    "bp_cur": int(m.group(5)),
                    "bp_max": int(m.group(6)),
                    "mv_cur": int(m.group(7)),
                    "mv_max": int(m.group(8)),
                    "alignment": int(m.group(9)),
                    "xp_cur": int(m.group(10)),
                    "xp_needed": int(m.group(11)),
                    "time_of_day": m.group(12),
                    "room_vnum": int(m.group(13)),
                },
            )

        m = BOT_FPROMPT_RE.match(s)
        if m:
            return ParsedEvent(
                kind="prompt_combat",
                plain=s,
                raw_ansi=raw_ansi,
                data={
                    "format": "bot_combat",
                    "in_combat": True,
                    "hp_cur": int(m.group(1)),
                    "hp_max": int(m.group(2)),
                    "mana_cur": int(m.group(3)),
                    "mana_max": int(m.group(4)),
                    "bp_cur": int(m.group(5)),
                    "bp_max": int(m.group(6)),
                    "mv_cur": int(m.group(7)),
                    "mv_max": int(m.group(8)),
                    "alignment": int(m.group(9)),
                    "xp_cur": int(m.group(10)),
                    "xp_needed": int(m.group(11)),
                    "time_of_day": m.group(12),
                    "room_vnum": int(m.group(13)),
                    "opponent_condition": m.group(14).strip(),
                },
            )

        m = NORMAL_PROMPT_RE.match(s)
        if m:
            return ParsedEvent(
                kind="prompt_standard",
                plain=s,
                raw_ansi=raw_ansi,
                data={
                    "format": "default_normal",
                    "in_combat": False,
                    "hp_cur": int(m.group(1)),
                    "hp_max": int(m.group(2)),
                    "resource_cur": int(m.group(3)),
                    "resource_max": int(m.group(4)),
                    "resource_type": m.group(5),
                    "mv_cur": int(m.group(6)),
                    "mv_max": int(m.group(7)),
                    "room_vnum": int(m.group(8)),
                },
            )

        m = COMBAT_PROMPT_RE.match(s)
        if m:
            return ParsedEvent(
                kind="prompt_combat",
                plain=s,
                raw_ansi=raw_ansi,
                data={
                    "format": "default_combat",
                    "in_combat": True,
                    "hp_cur": int(m.group(1)),
                    "hp_max": int(m.group(2)),
                    "resource_cur": int(m.group(3)),
                    "resource_max": int(m.group(4)),
                    "resource_type": m.group(5),
                    "mv_cur": int(m.group(6)),
                    "xp_cur": int(m.group(7)),
                    "xp_needed": int(m.group(8)),
                    "alignment": int(m.group(9)),
                    "time_of_day": m.group(10),
                },
            )

        return None

    def feed_line(self, raw_ansi: str, is_prompt_hint: bool = False) -> list[ParsedEvent]:
        plain = strip_ansi(raw_ansi)
        stripped = plain.strip()

        prompt_evt = self.try_parse_prompt(plain, raw_ansi)
        if prompt_evt is not None:
            flushed = self.flush_pending()
            self.mode = "normal"
            return flushed + [prompt_evt]

        if not stripped:
            return []

        m_hlist = HLIST_HEADER_RE.match(stripped)
        if m_hlist:
            flushed = self.flush_pending()
            self.mode = "hlist"
            self.hlist_range = (int(m_hlist.group(1)), int(m_hlist.group(2)))
            return flushed + [
                ParsedEvent(
                    kind="hlist_header",
                    plain=stripped,
                    raw_ansi=raw_ansi,
                    data={"low_level": int(m_hlist.group(1)), "high_level": int(m_hlist.group(2))},
                )
            ]

        if self.mode == "hlist":
            if SLIST_ENTRY_RE.search(stripped):
                flushed = self.flush_pending()
                self.mode = "slist"
                self._slist_buffer = (self._slist_buffer + " " + stripped).strip()
                return flushed + self._drain_slist_buffer(force=False)
            m_entry = HLIST_ENTRY_START_RE.match(plain)
            if m_entry:
                flushed = self.flush_pending()
                self._hlist_pending = {
                    "min_level": int(m_entry.group(1)),
                    "parts": [m_entry.group(2).strip()],
                    "raw_ansi": raw_ansi,
                }
                return flushed
            elif self._hlist_pending is not None:
                self._hlist_pending["parts"].append(stripped)
                self._hlist_pending["raw_ansi"] += "\n" + raw_ansi
                return []

        if self.mode == "slist":
            if self._slist_buffer or SLIST_ENTRY_RE.search(stripped):
                self._slist_buffer = (self._slist_buffer + " " + stripped).strip()
                evts = self._drain_slist_buffer(force=False)
                if not self._slist_buffer:
                    self.mode = "normal"
                return evts
            self.mode = "normal"

        if SLIST_ENTRY_RE.search(stripped):
            self.mode = "slist"
            self._slist_buffer = stripped
            evts = self._drain_slist_buffer(force=False)
            if not self._slist_buffer:
                self.mode = "normal"
            return evts

        if stripped in HUNGER_LINES:
            return [
                ParsedEvent(
                    kind="hunger",
                    plain=stripped,
                    raw_ansi=raw_ansi,
                    data={"severity": HUNGER_LINES[stripped]},
                )
            ]

        combat_evt = self._try_parse_combat_or_world(stripped, raw_ansi)
        if combat_evt is not None:
            return [combat_evt]

        return [
            ParsedEvent(
                kind="unknown",
                plain=stripped,
                raw_ansi=raw_ansi,
                data={"is_prompt_hint": is_prompt_hint},
            )
        ]

    def _try_parse_combat_or_world(self, s: str, raw_ansi: str) -> Optional[ParsedEvent]:
        m = MOB_DEAD_RE.match(s)
        if m:
            return ParsedEvent(kind="combat_kill", plain=s, raw_ansi=raw_ansi, data={"target": m.group(1)})

        m = XP_RE.match(s)
        if m:
            return ParsedEvent(kind="combat_xp", plain=s, raw_ansi=raw_ansi, data={"xp": int(m.group(1))})

        m = CORPSE_LOOT_RE.match(s)
        if m:
            return ParsedEvent(
                kind="combat_loot",
                plain=s,
                raw_ansi=raw_ansi,
                data={"amount": int(m.group(1)), "currency_or_item": m.group(2).strip(), "corpse_of": m.group(3).strip()},
            )

        m = CORPSE_HOLDS_RE.match(s)
        if m:
            return ParsedEvent(
                kind="combat_corpse_contents",
                plain=s,
                raw_ansi=raw_ansi,
                data={"corpse_of": m.group(1).strip(), "contents": m.group(2).strip()},
            )

        m = AVOIDANCE_RE.match(s)
        if m:
            return ParsedEvent(
                kind="combat_avoidance",
                plain=s,
                raw_ansi=raw_ansi,
                data={"action": m.group(1), "attacker": m.group(2)},
            )

        m = CONDITION_RE.match(s)
        if m:
            return ParsedEvent(
                kind="combat_condition",
                plain=s,
                raw_ansi=raw_ansi,
                data={"target": m.group(1), "condition": m.group(2)},
            )

        m = MOB_FLOAT_ARRIVAL_RE.match(s)
        if m:
            return ParsedEvent(
                kind="combat_arrival",
                plain=s,
                raw_ansi=raw_ansi,
                data={"mob": m.group(1), "direction": m.group(2)},
            )

        m = OUTGOING_SMITE_RE.match(s)
        if m:
            return ParsedEvent(
                kind="combat_outgoing",
                plain=s,
                raw_ansi=raw_ansi,
                data={"attack": m.group(1), "verb": m.group(2), "target": m.group(3)},
            )

        m = OUTGOING_HIT_RE.match(s)
        if m:
            return ParsedEvent(
                kind="combat_outgoing",
                plain=s,
                raw_ansi=raw_ansi,
                data={"attack": m.group(1), "verb": m.group(2), "target": m.group(3)},
            )

        m = INCOMING_HIT_RE.match(s)
        if m:
            return ParsedEvent(
                kind="combat_incoming",
                plain=s,
                raw_ansi=raw_ansi,
                data={"attacker": m.group(1), "attack": m.group(2), "verb": m.group(3)},
            )

        return None
