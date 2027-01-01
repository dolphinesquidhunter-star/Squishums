"""Autonomous Quest Parser, Planner & Runner for Dawn of Demise (Python 3.10+ stdlib only).

Part B:
1. Reads `help quests` and `quests` via CommandGate.
2. Parses quest requirements (including starter quest:
   "Find and slay Yigos, the Hobgoblin commander within the Hobgoblin Keep"),
   locates targets in `mobs`, `mob_spawns`, `areas`, `rooms`, and incorporates
   mapper `secret_discoveries` & hidden-exit/hidden-item discoveries.
3. Plans verified routes via `mapper.find_shortest_path`, executes steps through
   `CommandGate`, respects alignment rules and the 15-minute corpse timer, and
   records status & rewards persistently in SQLite `quests`.
4. Never repeats a failing quest command more than 3 times; places it on cooldown
   and moves on to another step or quest.
"""

from __future__ import annotations

import json
import logging
import re
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

from dod_bot_pkg.command_gate import CommandGate, FailedActionError
from dod_bot_pkg.config import QUEST_PRIORITY_MIN_LEVEL
from dod_bot_pkg.db import BotDatabase
from dod_bot_pkg.mapper import (
    CLERK_MOB_RE,
    detect_quest_clerk_info,
    extract_clerk_phrase,
    find_shortest_path,
)
from dod_bot_pkg.hunting import derive_mob_keywords
from dod_bot_pkg.parser import parse_quest_announcement_line, strip_ansi
from dod_bot_pkg.quest_catalog import QuestCatalogManager, RiddleSolver


def _mob_kw(name: str) -> str:
    kws = derive_mob_keywords(str(name or ""))
    return kws[0] if kws else "mob"
from dod_bot_pkg.survival import SurvivalPlanner

logger = logging.getLogger("dod_quests")

MAX_QUEST_CMD_RETRIES = 3

QUEST_HEADER_RE = re.compile(
    r"^(?:You have (?:no|\d+) (?:current )?quests?|Current Quests|Active Quests|Completed Quests|Quest Log)\s*:?$",
    re.IGNORECASE,
)
QUEST_TABLE_HEADER_RE = re.compile(
    r"^Quest\s+Name\s*\|\s*Area(?:\s*\|\s*Complete(?:d)?)?\s*$",
    re.IGNORECASE,
)
NUMBERED_PREFIX_RE = re.compile(r"^(?:\[?\d+\]?[.)]|[-*])\s*(.+)$")
STATUS_TAG_RE = re.compile(
    r"\s*(?:\[(completed|done|in progress|active|pending|failed)\]|-\s*(completed|done|in progress|active))\s*$",
    re.IGNORECASE,
)
REWARD_RE = re.compile(r"(?:Rewards?|Prize)\s*:\s*(.+)$", re.IGNORECASE)
FOR_REWARD_RE = re.compile(
    r"\bfor\s+(\d+\s*(?:xp|exp|qp|gold|coins?|quest\s+points?|experience)(?:[^.!'\"]*))",
    re.IGNORECASE,
)
LEVEL_REQ_RE = re.compile(r"(?:level|lvl)\s*(\d+)", re.IGNORECASE)
AREA_CLAUSE_RE = re.compile(
    r"\b(?:within|inside|in)\s+(?:the\s+)?([A-Z][A-Za-z0-9' -]{2,50}?)(?=\s+(?:for\s+\d+|to\s+earn|to\s+receive|and\s+return|and\s+bring)\b|\s*(?:[.,!'\"]|Reward:|Prize:|\[|$))",
    re.IGNORECASE,
)
SLAY_CLAUSE_RE = re.compile(
    r"\b(?:slay|kill|defeat|assassinate|vanquish)\s+([A-Za-z0-9' -]{2,50}?)(?:,|\s+(?:within|inside|in)\b|[.!]|$)",
    re.IGNORECASE,
)
FIND_ITEM_CLAUSE_RE = re.compile(
    r"\b(?:find|retrieve|recover|collect|bring|deliver|obtain)\s+(?!and\s+(?:slay|kill|defeat)\b)([A-Za-z0-9' -]{2,50}?)(?:,|\s+(?:from|within|inside|in|to)\b|[.!]|$)",
    re.IGNORECASE,
)
QUEST_COMPLETE_RE = re.compile(
    r"(?:You have completed (?:the|your) quest|Quest completed!?|Thank you for slaying Yigos|Congratulations! You receive|Reward:\s*(.+))",
    re.IGNORECASE,
)
QUESTMASTER_COMPLETE_CONFIRM_RE = re.compile(
    r"(?:questmaster\s+congratulates\s+you|you\s+have\s+completed\s+(?:the|your)\s+quest|"
    r"you\s+receive\s+\d+\s+(?:quest\s+points?|qp|glory)\b|"
    r"you\s+are\s+awarded\s+\d+\s+(?:quest\s+points?|qp|glory)\b)",
    re.IGNORECASE,
)
AUTHORITATIVE_NOT_COMPLETE_RE = re.compile(
    r"\b(?:haven't\s+finished|have\s+not\s+finished|not\s+finished|aren't\s+on\s+a\s+quest|"
    r"no\s+active\s+quest|incomplete|once\s+you\s+(?:finish|complete)|will\s+receive|"
    r"before\s+claiming\s+your\s+reward)\b",
    re.IGNORECASE,
)
NPC_ACK_ONLY_RE = re.compile(
    r"\b(?:nods|thanks|thank\s+you|smiles|very\s+well|good\s+job|takes\s+note)\b",
    re.IGNORECASE,
)
QUEST_PROGRESS_RE = re.compile(r"(?:progress|remaining|count)\s*[:(]?\s*(\d+)\s*/\s*(\d+)", re.IGNORECASE)
NON_PROGRESS_ERROR_RE = re.compile(
    r"\b(?:aren't here|not here|don't see|no such|nothing happens|cannot find|can't find|nobody here)\b",
    re.IGNORECASE,
)
RETURN_TO_NPC_RE = re.compile(
    r"\b(?:and\s+)?(?:return|report(?:\s+back)?|bring(?:\s+it|\s+them|\s+the\s+[^.,!]+)?(?:\s+back)?)\s+to\s+"
    r"(?:the\s+)?(?P<npc>[A-Za-z0-9' -]{2,45}?)"
    r"(?=\s+(?:within|inside|in|at|for|to\s+claim|to\s+receive)\b|[.,!?\n]|$)",
    re.IGNORECASE,
)
RETURN_BACK_CLAUSE_RE = re.compile(
    r"\b(?:and\s+(?:return|report\s+back)|return\s+to\s+me|report\s+back)\b",
    re.IGNORECASE,
)
RIDDLE_QUESTION_RE = re.compile(
    r"(?:answer\s+(?:this|my)\s+riddle[:\s]*['\"]?(?P<q1>[^'\"\n]{6,200})['\"]?|"
    r"riddle\s*:\s*['\"]?(?P<q2>[^'\"\n]{6,200})['\"]?|"
    r"['\"](?P<q3>[^'\"]{6,200}\?)['\"])",
    re.IGNORECASE,
)
SCRIPTED_ASK_RE = re.compile(
    r"\bask\s+(?:the\s+)?(?P<npc>[A-Za-z0-9' -]{2,40}?)\s+(?:about\s+)?['\"]?(?P<topic>[A-Za-z0-9' -]{2,40})['\"]?(?=[.!?\n,;]|$)",
    re.IGNORECASE,
)
SCRIPTED_LEVER_RE = re.compile(
    r"\b(?P<verb>pull|push|turn)\s+(?:the\s+)?(?P<obj>(?:[A-Za-z0-9'-]+\s+){0,2}(?:lever|switch|torch|dial|wheel|statue|handle|ring|chain|pedestal|tile|book))\b",
    re.IGNORECASE,
)
QUESTMASTER_TIME_RE = re.compile(
    r"(?:(?:(?P<hours>\d+)\s*(?:hours?|hrs?)(?:\s*(?:and|,)\s*)?)?(?P<mins>\d+)\s*(?:minutes?|mins?)\s*(?:left|remaining|to\s+complete|before)|"
    r"(?:time\s+remaining|time\s+left)\s*[:\-]\s*(?:(?P<hours2>\d+)\s*(?:hours?|hrs?)\s*)?(?P<mins2>\d+)\s*(?:minutes?|mins?)?)",
    re.IGNORECASE,
)
QUESTMASTER_LESS_MIN_RE = re.compile(r"\bless\s+than\s+a\s+minute\b", re.IGNORECASE)
DECORATIVE_LINE_RE = re.compile(r"^[-=+*~_| ]+$")

# Data-driven pattern definitions seeded into `quest_patterns` (new patterns can be added to
# this table or inserted directly into `quest_patterns` without changing classifier code).
DEFAULT_QUEST_PATTERNS: list[dict[str, Any]] = [
    {
        "quest_type": "speak_phrase",
        "priority": 10,
        "pattern_regex": (
            r"\b(?:speak|say|utter|tell|whisper|repeat)\s+"
            r"(?:to\s+(?:the\s+)?(?P<npc>[A-Za-z0-9' -]{2,45}?)\s+)?"
            r"['\"](?P<phrase>[^'\"]{2,120})['\"]"
            r"(?:\s+to\s+(?:the\s+)?(?P<npc2>[A-Za-z0-9' -]{2,45}?))?"
            r"(?:\s+(?:within|inside|in|at)\s+(?:the\s+)?(?P<area>[A-Z][A-Za-z0-9' -]{2,45}?))?"
            r"(?=\s+(?:for\s+\d+|to\s+earn|to\s+receive)\b|[.!?\n]|$)"
        ),
        "entity_groups": {"npc": "npc", "npc2": "npc2", "phrase": "phrase", "area": "area"},
    },
    {
        "quest_type": "deliver_item",
        "priority": 20,
        "pattern_regex": (
            r"\b(?:deliver|bring|hand|take|carry)\s+"
            r"(?:the\s+|a\s+|an\s+)?(?P<item>[A-Za-z0-9' -]{2,50}?)\s+to\s+"
            r"(?:the\s+)?(?P<npc>[A-Za-z0-9' -]{2,45}?)"
            r"(?:\s+(?:within|inside|in|at)\s+(?:the\s+)?(?P<area>[A-Z][A-Za-z0-9' -]{2,45}?))?"
            r"(?=\s+(?:for\s+\d+|to\s+earn|to\s+receive)\b|[.!?\n]|$)"
        ),
        "entity_groups": {"item": "item", "npc": "npc", "area": "area"},
    },
    {
        "quest_type": "collect_items",
        "priority": 30,
        "pattern_regex": (
            r"\b(?:collect|gather|harvest|amass|bring\s+back)\s+"
            r"(?P<count>\d+)\s+(?P<item>[A-Za-z0-9' -]{2,50}?)"
            r"(?:\s+from\s+(?:the\s+)?(?P<mob>[A-Za-z0-9' -]{2,45}?))?"
            r"(?:\s+(?:within|inside|in|at)\s+(?:the\s+)?(?P<area>[A-Z][A-Za-z0-9' -]{2,45}?))?"
            r"(?=\s+(?:for\s+\d+|to\s+earn|to\s+receive)\b|[.!?\n]|$)"
        ),
        "entity_groups": {"count": "count", "item": "item", "mob": "mob", "area": "area"},
    },
    {
        "quest_type": "fetch_item",
        "priority": 40,
        "pattern_regex": (
            r"\b(?:fetch|retrieve|recover|obtain|reclaim|find)\s+"
            r"(?:the\s+|a\s+|an\s+)?(?!and\s+(?:slay|kill|defeat)\b)"
            r"(?P<item>[A-Za-z0-9' -]{2,50}?)"
            r"(?:\s+from\s+(?:the\s+)?(?P<mob>[A-Za-z0-9' -]{2,45}?))?"
            r"(?:\s+(?:within|inside|in|at)\s+(?:the\s+)?(?P<area>[A-Z][A-Za-z0-9' -]{2,45}?))?"
            r"(?=\s+(?:for\s+\d+|to\s+earn|to\s+receive|and\s+return)\b|[.!?\n]|$)"
        ),
        "entity_groups": {"item": "item", "mob": "mob", "area": "area"},
    },
    {
        "quest_type": "kill_n_mobs",
        "priority": 50,
        "pattern_regex": (
            r"\b(?:slay|kill|defeat|hunt|eliminate|destroy)\s+"
            r"(?P<count>\d+)\s+(?P<mob>[A-Za-z0-9' -]{2,50}?)"
            r"(?:,|\s+(?:within|inside|in|at)\s+(?:the\s+)?(?P<area>[A-Z][A-Za-z0-9' -]{2,45}?))?"
            r"(?=\s+(?:for\s+\d+|to\s+earn|to\s+receive)\b|[.!?\n]|$)"
        ),
        "entity_groups": {"count": "count", "mob": "mob", "area": "area"},
    },
    {
        "quest_type": "kill_mob",
        "priority": 60,
        "pattern_regex": (
            r"\b(?:slay|kill|defeat|assassinate|vanquish)\s+"
            r"(?:the\s+)?(?P<mob>[A-Za-z0-9' -]{2,50}?)"
            r"(?:,\s*the\s+[^.!]+?)?"
            r"(?:\s+(?:within|inside|in|at)\s+(?:the\s+)?(?P<area>[A-Z][A-Za-z0-9' -]{2,45}?))?"
            r"(?=\s+(?:for\s+\d+|to\s+earn|to\s+receive)\b|[.!?\n]|$)"
        ),
        "entity_groups": {"mob": "mob", "area": "area"},
    },
    {
        "quest_type": "visit_location",
        "priority": 70,
        "pattern_regex": (
            r"\b(?:visit|seek|reach|enter|travel\s+to|explore)\s+"
            r"(?:the\s+)?(?P<room>[A-Za-z0-9' -]{2,50}?)"
            r"(?:\s+(?:within|inside|in|of)\s+(?:the\s+)?(?P<area>[A-Z][A-Za-z0-9' -]{2,45}?))?"
            r"(?=\s+(?:for\s+\d+|to\s+earn|to\s+receive)\b|[.!?\n]|$)"
        ),
        "entity_groups": {"room": "room", "area": "area"},
    },
]

HELP_PLACEHOLDER_MAP: dict[str, str] = {
    "count": "count",
    "num": "count",
    "number": "count",
    "n": "count",
    "mob": "mob",
    "monster": "mob",
    "creature": "mob",
    "enemy": "mob",
    "boss": "mob",
    "target_mob": "mob",
    "target": "mob",
    "item": "item",
    "object": "item",
    "loot": "item",
    "relic": "item",
    "target_item": "item",
    "npc": "npc",
    "clerk": "npc",
    "recipient": "npc",
    "giver": "npc",
    "questgiver": "npc",
    "area": "area",
    "zone": "area",
    "region": "area",
    "room": "room",
    "location": "room",
    "place": "room",
    "spot": "room",
    "phrase": "phrase",
    "words": "phrase",
    "passphrase": "phrase",
    "greeting": "phrase",
    "sentence": "phrase",
}

HELP_PLACEHOLDER_TOKEN_RE = re.compile(
    r"(?:<([a-zA-Z0-9_ ]+)>|\{([a-zA-Z0-9_ ]+)\}|\[([a-zA-Z0-9_ ]+)\])"
)
QUEST_ACTION_VERB_RE = re.compile(
    r"\b(?:slay|kill|defeat|hunt|purge|destroy|assassinate|vanquish|eliminate|"
    r"collect|gather|harvest|amass|fetch|retrieve|recover|reclaim|obtain|"
    r"deliver|bring|hand|give|carry|speak|say|whisper|utter|repeat|"
    r"visit|seek|reach|enter|explore|patrol|track\s+down)\b",
    re.IGNORECASE,
)


def _strip_leading_quest_wrappers(text: str) -> str:
    clean = strip_ansi(text).strip()
    # Strip help prefixes like "Example:" / "Sample:"
    clean = re.sub(
        r"^(?:example|examples|sample|wording|format|assignment)\s*:\s*",
        "",
        clean,
        flags=re.IGNORECASE,
    ).strip()
    # Strip NPC speech wrapper if present
    clean = re.sub(
        r"^.*?\b(?:says?|asks?|tells?\s+you|replies?|mutters?|whispers?|instructs?)\b[,:\s]*(?:to\s+you[,:\s]*)?",
        "",
        clean,
        count=1,
        flags=re.IGNORECASE,
    ).strip()
    if len(clean) >= 2 and (
        (clean[0] == '"' and clean[-1] == '"') or (clean[0] == "'" and clean[-1] == "'")
    ):
        clean = clean[1:-1].strip()
    return clean


def _infer_quest_type_from_slots(text: str, slot_names: set[str]) -> Optional[str]:
    low = text.lower()
    if not slot_names:
        return None
    if "phrase" in slot_names or re.search(r"\b(?:say|speak|utter|whisper|repeat|chant)\b", low):
        if "phrase" in slot_names:
            return "speak_phrase"
    if "item" in slot_names and (
        "npc" in slot_names or re.search(r"\b(?:deliver|hand|give)\b", low)
    ):
        return "deliver_item"
    if "item" in slot_names and (
        "count" in slot_names or re.search(r"\b(?:collect|gather|harvest|amass)\b", low)
    ):
        return "collect_items"
    if "item" in slot_names:
        return "fetch_item"
    if "mob" in slot_names and "count" in slot_names:
        return "kill_n_mobs"
    if "mob" in slot_names:
        return "kill_mob"
    if "room" in slot_names or "area" in slot_names:
        return "visit_location"
    if "npc" in slot_names:
        return "speak_phrase"
    return None


def _slot_regex_fragment(slot: str, wrapped_in_quotes: bool = False) -> str:
    if slot == "count":
        return r"(?P<count>\d+)"
    if slot == "phrase":
        if wrapped_in_quotes:
            return r"(?P<phrase>[^'\"]{2,120})"
        return r"['\"](?P<phrase>[^'\"]{2,120})['\"]"
    return rf"(?P<{slot}>[A-Za-z0-9' -]{{2,55}}?)"


def _literal_to_regex(chunk: str, *, allow_optional_article: bool = False, is_prefix: bool = False) -> str:
    s = chunk
    if is_prefix:
        s = s.lstrip(".,;:- ")
        # Keep only concise anchoring context if prefix is very long prose
        words = s.split()
        if len(words) > 6:
            s = " ".join(words[-5:])
            if chunk.endswith((" ", "\t")):
                s += " "
    opt_art = False
    if allow_optional_article and re.search(r"(?:^|\s)(?:the|a|an)\s+$", s, re.IGNORECASE):
        s = re.sub(r"(?:^|\s)(?:the|a|an)\s+$", " ", s, flags=re.IGNORECASE)
        opt_art = True

    trailing_ws = bool(s and s[-1].isspace())
    leading_ws = bool(s and s[0].isspace())
    core = re.sub(r"\s+", " ", s.strip())
    escaped = re.escape(core).replace(r"\ ", r"\s+") if core else ""
    parts: list[str] = []
    if is_prefix and escaped and core[0].isalnum():
        parts.append(r"\b")
    if leading_ws and escaped:
        parts.append(r"\s+")
    if escaped:
        parts.append(escaped)
    if (trailing_ws or (not escaped and leading_ws)) and (escaped or not is_prefix):
        parts.append(r"\s+")
    if allow_optional_article and (opt_art or trailing_ws):
        parts.append(r"(?:the\s+|an?\s+)?")
    return "".join(parts)


def _build_pattern_from_slots(
    body: str,
    slots: list[tuple[int, int, str, str]],
    *,
    test_text: Optional[str] = None,
) -> Optional[tuple[str, str, dict[str, str]]]:
    """Compile a named-group regex from ordered non-overlapping `(start, end, slot, val)` spans."""
    if not slots:
        return None
    # Deduplicate slot names (keep first occurrence of a given slot type)
    seen_slots: set[str] = set()
    unique_slots: list[tuple[int, int, str, str]] = []
    for start, end, slot, val in sorted(slots, key=lambda x: (x[0], -(x[1] - x[0]))):
        if unique_slots and start < unique_slots[-1][1]:
            continue
        if slot in seen_slots:
            continue
        seen_slots.add(slot)
        unique_slots.append((start, end, slot, val))

    if not unique_slots:
        return None

    quest_type = _infer_quest_type_from_slots(body, seen_slots)
    if not quest_type:
        return None

    regex_parts: list[str] = []
    entity_groups: dict[str, str] = {}
    cursor = 0
    for idx, (start, end, slot, _val) in enumerate(unique_slots):
        gap = body[cursor:start]
        is_pref = idx == 0
        # Check if quotes immediately wrap a phrase slot
        wrapped_quotes = (
            slot == "phrase"
            and start > 0
            and end < len(body)
            and body[start - 1] in ("'", '"')
            and body[end] in ("'", '"')
        )
        allow_art = slot in ("mob", "item", "npc", "room", "area")
        regex_parts.append(_literal_to_regex(gap, allow_optional_article=allow_art, is_prefix=is_pref))
        regex_parts.append(_slot_regex_fragment(slot, wrapped_in_quotes=wrapped_quotes))
        entity_groups[slot] = slot
        cursor = end

    tail = body[cursor:].strip()
    # Ignore trailing reward clauses or sentence-ending punctuation
    tail = re.sub(
        r"\s*(?:reward\s*:.*|for\s+\d+\s*(?:xp|exp|qp|gold|coins?|quest\s+points?|experience).*)$",
        "",
        tail,
        flags=re.IGNORECASE,
    ).strip()
    tail_clean = tail.rstrip(".,!?;:\"'")
    last_slot = unique_slots[-1][2]
    if tail_clean and len(tail_clean.split()) <= 4 and re.search(r"[A-Za-z0-9]", tail_clean):
        # Preserve explicit trailing anchor quote/words if present
        lead_space = r"\s+" if (body[cursor : cursor + 1].isspace() or tail_clean[0].isalnum()) else ""
        if tail_clean[0] in ("'", '"'):
            lead_space = ""
        regex_parts.append(lead_space + re.escape(re.sub(r"\s+", " ", tail_clean)).replace(r"\ ", r"\s+"))
    elif last_slot != "count":
        regex_parts.append(r"(?=\s+(?:for\s+\d+|to\s+earn|to\s+receive)\b|[.!?\n,;]|$)")

    pattern_regex = "".join(regex_parts).strip()
    if not pattern_regex:
        return None
    try:
        rx = re.compile(pattern_regex, re.IGNORECASE)
    except re.error:
        return None
    probe = test_text if test_text is not None else body
    if not rx.search(probe):
        return None
    return quest_type, pattern_regex, entity_groups


_DUMMY_SLOT_VALUES: dict[str, str] = {
    "count": "3",
    "mob": "sample mob",
    "item": "sample item",
    "npc": "Sample Npc",
    "area": "Sample Area",
    "room": "Sample Room",
    "phrase": "sample phrase",
}


def _extract_help_template_pattern(example_line: str) -> Optional[tuple[str, str, dict[str, str]]]:
    """Convert placeholder templates like 'Purge <count> <mob> haunting <area>.' into quest_patterns."""
    body = _strip_leading_quest_wrappers(example_line)
    if not body:
        return None
    slots: list[tuple[int, int, str, str]] = []
    for m in HELP_PLACEHOLDER_TOKEN_RE.finditer(body):
        tok = (m.group(1) or m.group(2) or m.group(3) or "").strip().lower().replace(" ", "_")
        slot = HELP_PLACEHOLDER_MAP.get(tok)
        if not slot:
            for k, v in HELP_PLACEHOLDER_MAP.items():
                if k in tok:
                    slot = v
                    break
        if slot:
            slots.append((m.start(), m.end(), slot, tok))
    if not slots:
        return None
    # Build concrete probe text so _build_pattern_from_slots self-verifies the compiled regex
    probe_parts: list[str] = []
    cur = 0
    for s, e, slot, _tok in slots:
        probe_parts.append(body[cur:s])
        probe_parts.append(_DUMMY_SLOT_VALUES.get(slot, "sample value"))
        cur = e
    probe_parts.append(body[cur:])
    probe_text = "".join(probe_parts)
    return _build_pattern_from_slots(body, slots, test_text=probe_text)


def _find_entity_slots_in_text(
    db: BotDatabase,
    body: str,
    *,
    area_hint: Optional[str] = None,
    allow_syntactic_fallback: bool = True,
) -> list[tuple[int, int, str, str]]:
    """Locate mob, item, npc, area, room, count, and phrase spans in sample/example text."""
    candidates: list[tuple[int, int, str, str, int]] = []  # (start, end, slot, val, score)

    def add_db_terms(terms: list[str], default_slot: str, base_score: int) -> None:
        unique_terms = sorted({str(t).strip() for t in terms if t and len(str(t).strip()) >= 2}, key=len, reverse=True)
        for term in unique_terms:
            for m in re.finditer(rf"(?<![A-Za-z0-9]){re.escape(term)}(?![A-Za-z0-9])", body, re.IGNORECASE):
                slot = default_slot
                before = body[: m.start()].lower()
                if default_slot == "mob" and re.search(r"\b(?:to|for|ask|tell|whisper\s+to)\s+(?:the\s+)?$", before):
                    slot = "npc"
                candidates.append((m.start(), m.end(), slot, m.group(0), base_score + len(term)))

    area_terms = [r["name"] for r in db.conn.execute("SELECT name FROM areas").fetchall()]
    if area_hint:
        area_terms.append(area_hint)
    room_terms = [r["title"] for r in db.conn.execute("SELECT title FROM rooms").fetchall()]
    item_terms = [r["name"] for r in db.conn.execute("SELECT DISTINCT name FROM items").fetchall()]
    npc_terms = [r["mob_name"] for r in db.conn.execute("SELECT DISTINCT mob_name FROM quest_givers").fetchall()]
    mob_terms = [r["name"] for r in db.conn.execute("SELECT name FROM mobs").fetchall()]

    add_db_terms(npc_terms, "npc", 120)
    add_db_terms(area_terms, "area", 110)
    add_db_terms(room_terms, "room", 105)
    add_db_terms(item_terms, "item", 100)
    add_db_terms(mob_terms, "mob", 95)

    # Quoted phrases
    for m in re.finditer(r"['\"]([^'\"]{2,100})['\"]", body):
        candidates.append((m.start(1), m.end(1), "phrase", m.group(1), 130))

    # Numeric counts (skip level / reward quantities)
    for m in re.finditer(r"\b(\d+)\b", body):
        before = body[max(0, m.start() - 12) : m.start()].lower()
        after = body[m.end() : m.end() + 18].lower()
        if re.search(r"\b(?:level|lvl)\s*$", before) or re.match(
            r"\s*(?:xp|exp|qp|gold|coins?|quest\s+points?|minutes?|mins?|hours?)\b", after
        ):
            continue
        candidates.append((m.start(), m.end(), "count", m.group(1), 90))

    # Syntactic fallback when help examples or novel texts name entities not yet in tables
    if allow_syntactic_fallback:
        low = body.lower()
        # Area/Location after within/inside/in/at
        m_area = re.search(
            r"\b(?:within|inside|in|at|haunting|terrorizing|prowling\s+inside)\s+(?:the\s+)?"
            r"([A-Z][A-Za-z0-9' -]{2,45}?)(?=\s+(?:for\s+\d+|to\s+earn|to\s+receive)\b|[.!?\n,;]|$)",
            body,
        )
        if m_area:
            candidates.append((m_area.start(1), m_area.end(1), "area", m_area.group(1), 40))

        # Deliver/Give/Hand <item> to <npc>
        m_deliv = re.search(
            r"\b(?:deliver|bring|hand|give|carry|take)\s+(?:the\s+|a\s+|an\s+)?"
            r"([A-Za-z0-9' -]{2,45}?)\s+(?:over\s+)?to\s+(?:the\s+)?"
            r"([A-Za-z0-9' -]{2,45}?)(?=\s+(?:within|inside|in|at)\b|[.!?\n,;]|$)",
            body,
            re.IGNORECASE,
        )
        if m_deliv:
            candidates.append((m_deliv.start(1), m_deliv.end(1), "item", m_deliv.group(1), 45))
            candidates.append((m_deliv.start(2), m_deliv.end(2), "npc", m_deliv.group(2), 45))

        # Recover/Collect/Fetch <item> (from/by <mob>)?
        m_item = re.search(
            r"\b(?:collect|gather|harvest|fetch|retrieve|recover|reclaim|obtain)\s+(?:\d+\s+)?(?:the\s+|a\s+|an\s+)?"
            r"([A-Za-z0-9' -]{2,45}?)(?=\s+(?:from|carried\s+by|stolen\s+by|within|inside|in|at)\b|[.!?\n,;]|$)",
            body,
            re.IGNORECASE,
        )
        if m_item:
            candidates.append((m_item.start(1), m_item.end(1), "item", m_item.group(1), 42))

        m_from_mob = re.search(
            r"\b(?:from|carried\s+by|stolen\s+by)\s+(?:the\s+|a\s+|an\s+)?"
            r"([A-Za-z0-9' -]{2,45}?)(?=\s+(?:within|inside|in|at|lurking)\b|[.!?\n,;]|$)",
            body,
            re.IGNORECASE,
        )
        if m_from_mob:
            candidates.append((m_from_mob.start(1), m_from_mob.end(1), "mob", m_from_mob.group(1), 38))

        # Kill/Slay/Hunt/Purge <count>? <mob>
        m_kill = re.search(
            r"\b(?:slay|kill|defeat|hunt(?:\s+down)?|purge|track(?:\s+down)?|destroy|eliminate|vanquish)\s+"
            r"(?:\d+\s+)?(?:the\s+|a\s+|an\s+)?"
            r"([A-Za-z0-9' -]{2,45}?)(?=\s+(?:within|inside|in|at|haunting|terrorizing|prowling|lurking)\b|[.!?\n,;]|$)",
            body,
            re.IGNORECASE,
        )
        if m_kill:
            candidates.append((m_kill.start(1), m_kill.end(1), "mob", m_kill.group(1), 44))

        # Visit/Explore <room>
        if re.search(r"\b(?:visit|seek|reach|enter|explore|patrol)\b", low):
            m_vis = re.search(
                r"\b(?:visit|seek|reach|enter|explore|patrol)\s+(?:the\s+)?"
                r"([A-Za-z0-9' -]{2,45}?)(?=\s+(?:within|inside|in|of)\b|[.!?\n,;]|$)",
                body,
                re.IGNORECASE,
            )
            if m_vis:
                candidates.append((m_vis.start(1), m_vis.end(1), "room", m_vis.group(1), 40))

    # Greedily select highest-scoring non-overlapping spans, preferring unique slot types
    candidates.sort(key=lambda c: (-c[4], c[0]))
    chosen: list[tuple[int, int, str, str]] = []
    used_slots: set[str] = set()
    for s, e, slot, val, _sc in candidates:
        if slot in used_slots:
            continue
        if any(not (e <= cs or s >= ce) for cs, ce, _, _ in chosen):
            continue
        chosen.append((s, e, slot, val))
        used_slots.add(slot)

    chosen.sort(key=lambda x: x[0])
    return chosen


def learn_quest_patterns_from_help(db: BotDatabase) -> dict[str, Any]:
    """Read quest-related help_topics rows, extract rules/rewards/examples, and seed quest_patterns."""
    topics = db.get_quest_help_topics()
    commands: list[str] = []
    abandon_rules: list[str] = []
    time_limit_rules: list[str] = []
    reward_types: list[str] = []
    example_wordings: list[dict[str, Any]] = []
    time_limit_minutes: Optional[int] = None
    supports_abandon = False
    supports_refuse = False
    abandon_command: Optional[str] = None
    patterns_added = 0

    cmd_candidates = (
        "quest abandon",
        "quest refuse",
        "quest complete",
        "quest request",
        "quest list",
        "quest info",
        "quest status",
        "quest accept",
        "quest time",
        "quest points",
        "quests",
        "quest",
        "abandon",
        "refuse",
        "complete",
        "turnin",
        "give",
        "deliver",
        "say",
        "speak",
        "ask",
        "pull",
        "push",
        "turn",
    )
    reward_candidates = (
        "quest points",
        "experience",
        "practices",
        "practice",
        "equipment",
        "clan points",
        "coins",
        "gold",
        "silver",
        "items",
        "gear",
        "fame",
        "exp",
        "xp",
        "qp",
    )

    for topic in topics:
        kw = str(topic["primary_keyword"])
        body = strip_ansi(str(topic.get("body_plain") or ""))
        if not body:
            continue
        low = body.lower()

        for cmd in cmd_candidates:
            if re.search(rf"\b{re.escape(cmd)}\b", low) and cmd not in commands:
                commands.append(cmd)
        if re.search(r"\bquest\s+abandon\b", low):
            supports_abandon = True
            abandon_command = abandon_command or "quest abandon"
        elif re.search(r"\babandon\b", low):
            supports_abandon = True
            abandon_command = abandon_command or "abandon"
        if re.search(r"\bquest\s+refuse\b", low):
            supports_refuse = True
            abandon_command = abandon_command or "quest refuse"
        elif re.search(r"\brefuse\b", low):
            supports_refuse = True
            abandon_command = abandon_command or "refuse"

        for rtok in reward_candidates:
            if re.search(rf"\b{re.escape(rtok)}\b", low) and rtok not in reward_types:
                reward_types.append(rtok)

        for raw_line in body.splitlines():
            line = raw_line.strip()
            if not line:
                continue
            line_low = line.lower()

            if any(tok in line_low for tok in ("abandon", "refuse", "cancel", "penalty", "wait")):
                if line not in abandon_rules:
                    abandon_rules.append(line)

            if any(tok in line_low for tok in ("time limit", "timeout", "expire", "minutes", "mins", "hours", "timer")):
                if line not in time_limit_rules:
                    time_limit_rules.append(line)
                m_min = re.search(r"(\d+)\s*(?:minutes?|mins?)\b", line_low)
                if m_min and time_limit_minutes is None:
                    time_limit_minutes = int(m_min.group(1))
                else:
                    m_hr = re.search(r"(\d+)\s*(?:hours?|hrs?)\b", line_low)
                    if m_hr and time_limit_minutes is None:
                        time_limit_minutes = int(m_hr.group(1)) * 60

            # Skip pure syntax/see-also lines when mining example quest wordings
            if re.match(r"^(?:syntax|usage|see\s+also|related)\s*:", line_low):
                continue

            candidates_on_line: list[str] = []
            m_ex = re.match(
                r"^(?:example|examples|sample|wording|format|assignment|clerk)\s*:\s*(.+)$",
                line,
                re.IGNORECASE,
            )
            if m_ex:
                ex_inner = m_ex.group(1).strip()
                if len(ex_inner) >= 2 and (
                    (ex_inner[0] == '"' and ex_inner[-1] == '"')
                    or (ex_inner[0] == "'" and ex_inner[-1] == "'")
                ):
                    ex_inner = ex_inner[1:-1].strip()
                if ex_inner:
                    candidates_on_line.append(ex_inner)

            for qm in re.finditer(r"['\"]([^'\"]{10,180})['\"]", line):
                q_inner = qm.group(1).strip()
                if HELP_PLACEHOLDER_TOKEN_RE.search(q_inner) or QUEST_ACTION_VERB_RE.search(q_inner):
                    if q_inner not in candidates_on_line:
                        candidates_on_line.append(q_inner)

            if not candidates_on_line and HELP_PLACEHOLDER_TOKEN_RE.search(line):
                candidates_on_line.append(line)
            elif not candidates_on_line and re.match(r"^(?:[-*]|\d+[.)])\s+", line) and QUEST_ACTION_VERB_RE.search(line):
                candidates_on_line.append(re.sub(r"^(?:[-*]|\d+[.)])\s+", "", line).strip())

            for cand in candidates_on_line:
                built = _extract_help_template_pattern(cand)
                if built is None:
                    cleaned_cand = _strip_leading_quest_wrappers(cand)
                    if QUEST_ACTION_VERB_RE.search(cleaned_cand):
                        slots = _find_entity_slots_in_text(db, cleaned_cand, allow_syntactic_fallback=True)
                        built = _build_pattern_from_slots(cleaned_cand, slots)
                if built is not None:
                    qtype, regex_str, ent_groups = built
                    pid = db.upsert_quest_pattern(
                        quest_type=qtype,
                        pattern_regex=regex_str,
                        entity_groups=ent_groups,
                        source_help_keyword=kw,
                        status="active",
                        priority=25,
                    )
                    patterns_added += 1
                    example_wordings.append(
                        {
                            "source_help_keyword": kw,
                            "example": cand,
                            "quest_type": qtype,
                            "pattern_id": pid,
                            "pattern_regex": regex_str,
                        }
                    )

    summary = {
        "topics_read": len(topics),
        "source_keywords": [t["primary_keyword"] for t in topics],
        "commands": commands,
        "supports_abandon": supports_abandon,
        "supports_refuse": supports_refuse,
        "abandon_command": abandon_command,
        "abandon_refuse_rules": abandon_rules,
        "time_limit_minutes": time_limit_minutes,
        "time_limit_rules": time_limit_rules,
        "reward_types": reward_types,
        "patterns_added": patterns_added,
        "example_wordings": example_wordings,
    }
    db.set_kv("quest_help_extracted_rules", summary)
    return summary


@dataclass
class ParsedQuest:
    name: str
    raw_line: str
    status: str = "pending"
    objective_type: str = "general"
    quest_type: str = "other"
    target_mob: Optional[str] = None
    target_item: Optional[str] = None
    target_area: Optional[str] = None
    target_npc: Optional[str] = None
    target_room: Optional[str] = None
    target_count: int = 1
    target_phrase: Optional[str] = None
    pattern_id: Optional[int] = None
    rewards_text: Optional[str] = None
    min_level: Optional[int] = None
    needs_review: bool = False
    requirements: dict[str, Any] = field(default_factory=dict)
    steps: list[dict[str, Any]] = field(default_factory=list)


class QuestManager:
    """Autonomous quest parser, planner, and CommandGate executor."""

    def __init__(
        self,
        db: BotDatabase,
        gate: CommandGate,
        survival: SurvivalPlanner,
        *,
        learning: Optional[Any] = None,
        catalogue: Optional[Any] = None,
        combat: Optional[Any] = None,
        skills: Optional[Any] = None,
        bosses: Optional[Any] = None,
        quest_priority_min_level: int = QUEST_PRIORITY_MIN_LEVEL,
        quest_report_path: str = "docs/quest_report.txt",
        riddle_pacing_sec: float = 0.5,
        knowledge: Optional[Any] = None,
        world_intel: Optional[Any] = None,
        wall_clock: Optional[Callable[[], float]] = None,
    ) -> None:
        self.db = db
        self.gate = gate
        self.survival = survival
        self.learning = learning
        self.catalogue = catalogue
        self.combat = combat
        self.skills = skills
        self.bosses = bosses
        self.knowledge = knowledge
        self.world_intel = world_intel
        self._wall_clock = wall_clock
        self.quest_priority_min_level = int(quest_priority_min_level)
        self.catalog = QuestCatalogManager(db, report_path=quest_report_path)
        self.riddles = RiddleSolver(db, gate, pacing_delay_sec=riddle_pacing_sec)
        saved_fails = self.db.get_kv("quest_cmd_fail_counts", {}) or {}
        self._cmd_fail_counts: dict[str, int] = {str(k): int(v) for k, v in saved_fails.items()}
        self._quest_help_rules: dict[str, Any] = {}
        self.integration: Optional[Any] = None
        self.seed_default_quest_patterns()

    def get_documented_quest_guidance(
        self, quest_name_or_area: str, *, player_level: Optional[int] = None
    ) -> dict[str, Any]:
        """Retrieve documented/verified quest entries, givers, prerequisites, rewards, and travel hints."""
        unified: dict[str, Any] = {}
        if self.knowledge is not None and hasattr(self.knowledge, "query_unified_guidance"):
            try:
                unified = self.knowledge.query_unified_guidance(
                    quest_name_or_area,
                    domain="quest",
                    entity_type="quest",
                    level=player_level,
                    world_intel=self.world_intel,
                )
            except Exception:
                unified = {}
        repo_matches: list[dict[str, Any]] = []
        try:
            from dod_bot_pkg.knowledge_access import KnowledgeRepository

            repo = KnowledgeRepository(self.db)
            repo_matches = repo.search(quest_name_or_area, domain="quests", level=player_level, limit=5)
            if not repo_matches:
                repo_matches = repo.search(quest_name_or_area, domain="help", level=player_level, limit=3)
        except Exception:
            repo_matches = []
        if self.world_intel is None:
            return {
                "query": quest_name_or_area,
                "matches": [],
                "travel_methods": [],
                "unified_guidance": unified,
                "uncertainty_flags": unified.get("uncertainty_flags", []),
                "repository_matches": repo_matches,
            }
        matches = self.world_intel.search_entities(quest_name_or_area, category="quest", limit=10)
        if player_level is not None:
            lvl = int(player_level)
            matches = [
                m for m in matches
                if int((m.get("structured") or {}).get("min_level") or 0) <= lvl + 2
            ]
        travel = self.world_intel.find_travel_methods(quest_name_or_area)
        return {
            "query": quest_name_or_area,
            "matches": matches,
            "travel_methods": travel,
            "unified_guidance": unified,
            "uncertainty_flags": unified.get("uncertainty_flags", []),
            "repository_matches": repo_matches,
        }

    def _now_utc(self) -> float:
        if self._wall_clock is not None:
            return float(self._wall_clock())
        surv_utc = getattr(self.survival, "_now_utc", None)
        if callable(surv_utc):
            return float(surv_utc())
        clk = getattr(self.gate, "_clock", None)
        if clk is not None and clk is not time.monotonic:
            val = float(clk())
            return val if val >= 1_000_000_000.0 else (1_700_000_000.0 + val)
        return float(time.time())

    def _char_level_for_path(self, player_state: Optional[dict[str, Any]] = None) -> Optional[int]:
        st = player_state or self.db.get_character_state()
        raw_lvl = st.get("level")
        return int(raw_lvl) if raw_lvl is not None else None

    def learn_patterns_from_help(self) -> dict[str, Any]:
        """Extract quest rules, rewards, commands, and initial patterns from saved help topics."""
        summary = learn_quest_patterns_from_help(self.db)
        body = self.db.get_help_topic_body("quests")
        if body:
            self._quest_help_rules = self.parse_help_quests_rules(body)
        return summary

    def seed_default_quest_patterns(self) -> int:
        count = 0
        for spec in DEFAULT_QUEST_PATTERNS:
            self.db.upsert_quest_pattern(
                quest_type=spec["quest_type"],
                pattern_regex=spec["pattern_regex"],
                entity_groups=spec["entity_groups"],
                source_help_keyword="builtin_data_table",
                status="active",
                priority=int(spec.get("priority", 100)),
            )
            count += 1
        return count

    def _save_fail_counts(self) -> None:
        self.db.set_kv("quest_cmd_fail_counts", self._cmd_fail_counts)

    @staticmethod
    def parse_help_quests_rules(help_text: Optional[str]) -> dict[str, Any]:
        """Extract commands, abandon/refuse rules, time limits, and rewards confirmed by help text."""
        if not help_text:
            return {
                "commands": [],
                "supports_abandon": False,
                "supports_refuse": False,
                "abandon_command": None,
                "abandon_refuse_rules": [],
                "time_limit_minutes": None,
                "time_limit_rules": [],
                "reward_types": [],
                "raw": "",
            }
        low = help_text.lower()
        confirmed: list[str] = []
        for cmd in (
            "quest abandon",
            "quest refuse",
            "quest complete",
            "quest request",
            "quest list",
            "quest info",
            "quest time",
            "quest accept",
            "quests",
            "quest",
            "say",
            "ask",
            "pull",
            "push",
            "turn",
            "abandon",
            "refuse",
            "complete",
            "turnin",
            "give",
            "deliver",
        ):
            if re.search(rf"\b{re.escape(cmd)}\b", low) and cmd not in confirmed:
                confirmed.append(cmd)
        abandon_cmd: Optional[str] = None
        if re.search(r"\bquest\s+abandon\b", low):
            abandon_cmd = "quest abandon"
        elif re.search(r"\babandon\b", low):
            abandon_cmd = "abandon"
        elif re.search(r"\bquest\s+refuse\b", low):
            abandon_cmd = "quest refuse"
        elif re.search(r"\brefuse\b", low):
            abandon_cmd = "refuse"

        abandon_rules: list[str] = []
        time_limit_rules: list[str] = []
        time_limit_minutes: Optional[int] = None
        for raw_line in help_text.splitlines():
            line = raw_line.strip()
            if not line:
                continue
            llow = line.lower()
            if any(tok in llow for tok in ("abandon", "refuse", "cancel", "penalty")):
                abandon_rules.append(line)
            if any(tok in llow for tok in ("time limit", "timeout", "expire", "minutes", "mins", "hours", "timer")):
                time_limit_rules.append(line)
                m_min = re.search(r"(\d+)\s*(?:minutes?|mins?)\b", llow)
                if m_min and time_limit_minutes is None:
                    time_limit_minutes = int(m_min.group(1))
                else:
                    m_hr = re.search(r"(\d+)\s*(?:hours?|hrs?)\b", llow)
                    if m_hr and time_limit_minutes is None:
                        time_limit_minutes = int(m_hr.group(1)) * 60

        reward_types = [
            tok
            for tok in ("quest points", "experience", "practice", "equipment", "gold", "coins", "items", "exp", "xp", "qp")
            if re.search(rf"\b{re.escape(tok)}\b", low)
        ]
        return {
            "commands": confirmed,
            "supports_abandon": "abandon" in confirmed or "quest abandon" in confirmed,
            "supports_refuse": "refuse" in confirmed or "quest refuse" in confirmed,
            "abandon_command": abandon_cmd,
            "abandon_refuse_rules": abandon_rules,
            "time_limit_minutes": time_limit_minutes,
            "time_limit_rules": time_limit_rules,
            "reward_types": reward_types,
            "raw": help_text,
        }

    @staticmethod
    def is_starter_quest(quest: dict[str, Any]) -> bool:
        name = str(quest.get("name") or "").lower()
        raw = str(quest.get("raw_line") or "").lower()
        mob = str(quest.get("target_mob") or "").lower()
        src = str(quest.get("source_type") or "").strip().lower()
        if src in ("clerk", "questmaster", "catalog", "quest_guide"):
            return False
        return (
            src == "starter"
            or "yigos" in name
            or "yigos" in raw
            or "yigos" in mob
            or "hobgoblin commander" in name
        )

    # ------------------------------------------------------------------
    # 1. Read `help quests` and `quests` via CommandGate
    # ------------------------------------------------------------------
    async def ensure_quest_help_read(self) -> Optional[str]:
        body = self.db.get_help_topic_body("quests")
        if body is not None:
            self._quest_help_rules = self.parse_help_quests_rules(body)
            return body
        cd_key = "quests:help:quests"
        if self.gate.is_on_cooldown(cd_key):
            return None
        try:
            res = await self.gate.send("help quests", cooldown_key=cd_key)
        except FailedActionError:
            return None
        if res.outcome == "ok" and res.lines:
            raw = "\n".join(res.lines)
            plain = "\n".join(strip_ansi(l) for l in res.lines)
            self.db.save_command_capture("help quests", raw, plain)
            self.db.upsert_help_topic(
                primary_keyword="QUESTS",
                min_level=0,
                aliases=["QUEST", "QUESTS"],
                keywords_raw="QUESTS",
                body_raw_ansi=raw,
                body_plain=plain,
            )
            self._quest_help_rules = self.parse_help_quests_rules(plain)
            return plain
        return None

    # ------------------------------------------------------------------
    # 1b. Quest Givers (Clerks in Towns)
    # ------------------------------------------------------------------
    def observe_room_for_clerk(
        self,
        room_key: str,
        lines: list[str],
        area: str,
        *,
        room_vnum: Optional[int] = None,
    ) -> Optional[dict[str, Any]]:
        info = detect_quest_clerk_info(lines)
        if not info:
            return None
        self.db.upsert_quest_giver(
            room_key=room_key,
            mob_name=info["mob_name"],
            area=area,
            trigger_text=info["trigger_text"],
            requested_phrase=info["requested_phrase"],
        )
        st = self.db.get_character_state()
        self.record_and_learn_from_sample(
            info["trigger_text"],
            area=area,
            level=st.get("level"),
            outcome="clerk_observed" if info["requested_phrase"] else "clerk_unparsed",
            sample_kind="clerk_room",
        )
        if not info["requested_phrase"]:
            self.db.log_unknown_line(
                raw_ansi="\n".join(lines),
                plain_text=info["trigger_text"],
                context_mode="quest_clerk_unparsed_phrase",
                room_vnum=room_vnum,
            )
        return info

    def propose_pattern_from_sample(
        self,
        text: str,
        *,
        area: Optional[str] = None,
    ) -> Optional[dict[str, Any]]:
        """Propose a reusable `status='proposed'` pattern from surrounding words around entities."""
        body = _strip_leading_quest_wrappers(text)
        if not body:
            return None
        slots = _find_entity_slots_in_text(
            self.db,
            body,
            area_hint=area,
            allow_syntactic_fallback=True,
        )
        built = _build_pattern_from_slots(body, slots)
        if built is None:
            return None
        qtype, pattern_regex, entity_groups = built
        pid = self.db.upsert_quest_pattern(
            quest_type=qtype,
            pattern_regex=pattern_regex,
            entity_groups=entity_groups,
            source_help_keyword="sample_proposal",
            status="proposed",
            priority=80,
            solved_count=0,
        )
        return {
            "pattern_id": pid,
            "quest_type": qtype,
            "pattern_regex": pattern_regex,
            "entity_groups": entity_groups,
            "status": "proposed",
        }

    _NEGATIVE_SAMPLE_RE = re.compile(
        r"^\s*(?:huh\?|what\?|invalid command|nothing happens|"
        r"you (?:can't|cannot|don't|do not|aren't|haven't|must be)|"
        r"nobody here|they aren't here|there is no|no quest|not enough)\b",
        re.IGNORECASE,
    )

    def record_and_learn_from_sample(
        self,
        text: str,
        *,
        area: Optional[str] = None,
        level: Optional[int] = None,
        outcome: str = "pending",
        sample_kind: str = "assignment",
    ) -> dict[str, Any]:
        """Store raw sample in `quest_samples`, match against active/verified patterns, else propose new."""
        clean = strip_ansi(text).strip()
        if (
            not clean
            or len(clean) < 8
            or self._NEGATIVE_SAMPLE_RE.search(clean)
            or outcome in ("failed", "refused", "rejected", "error")
        ):
            return {
                "sample_id": None,
                "matched": False,
                "pattern_id": None,
                "proposed_pattern_id": None,
                "quest_type": "other",
                "entities": {},
                "needs_review": False,
                "rejected_negative": True,
            }
        classified = self.classify_and_extract_quest(clean)
        pattern_id = classified.get("pattern_id")
        if pattern_id is not None and classified.get("quest_type") != "other":
            sample_id = self.db.upsert_quest_sample(
                text=clean,
                area=area or classified["entities"].get("area"),
                level=level,
                outcome=outcome,
                sample_kind=sample_kind,
                matched_pattern_id=int(pattern_id),
                proposed_pattern_id=None,
                needs_review=False,
            )
            return {
                "sample_id": sample_id,
                "matched": True,
                "pattern_id": int(pattern_id),
                "proposed_pattern_id": None,
                "quest_type": classified["quest_type"],
                "entities": classified["entities"],
                "needs_review": False,
            }

        proposed = self.propose_pattern_from_sample(clean, area=area)
        proposed_id = proposed["pattern_id"] if proposed else None
        sample_id = self.db.upsert_quest_sample(
            text=clean,
            area=area,
            level=level,
            outcome=outcome,
            sample_kind=sample_kind,
            matched_pattern_id=None,
            proposed_pattern_id=proposed_id,
            needs_review=True,
        )
        return {
            "sample_id": sample_id,
            "matched": False,
            "pattern_id": None,
            "proposed_pattern_id": proposed_id,
            "proposed_pattern": proposed,
            "quest_type": "other",
            "entities": classified["entities"],
            "needs_review": True,
        }

    def mark_sample_quest_solved(
        self,
        sample_text: str,
        *,
        outcome: str = "completed",
        rewards_text: Optional[str] = None,
    ) -> dict[str, Any]:
        """Mark a sample-based quest solved and promote its proposed pattern (`solved_count += 1`)."""
        clean = strip_ansi(sample_text).strip()
        row = self.db.conn.execute(
            "SELECT * FROM quest_samples WHERE text = ?", (clean,)
        ).fetchone()
        if not row:
            return {"updated": False, "reason": "sample_not_found"}
        sdict = dict(row)
        pid = sdict.get("matched_pattern_id") or sdict.get("proposed_pattern_id")
        if pid:
            self.db.increment_quest_pattern_solved(int(pid))
        self.db.update_quest_sample_outcome(
            clean,
            outcome,
            matched_pattern_id=int(pid) if pid else None,
            needs_review=False,
        )
        # Also mark matching quest record completed if present
        qrow = self.db.conn.execute(
            "SELECT * FROM quests WHERE raw_assignment_text = ? OR raw_line = ? LIMIT 1",
            (clean, clean),
        ).fetchone()
        if qrow:
            self.db.update_quest_status(
                qrow["name"],
                "completed",
                rewards_text=rewards_text,
                needs_review=False,
            )
        return {
            "updated": True,
            "promoted_pattern_id": int(pid) if pid else None,
        }

    def can_accept_new_quest(
        self, player_state: Optional[dict[str, Any]] = None
    ) -> tuple[bool, str]:
        st = player_state or self.db.get_character_state()
        if self.survival.corpse_time_remaining() is not None:
            return False, "corpse_recovery_active"

        hp_cur = st.get("hp_cur")
        hp_max = st.get("hp_max")
        if hp_cur is not None and hp_max is not None and int(hp_max) > 0:
            if (int(hp_cur) / int(hp_max)) < 0.65:
                return False, "hp_low"

        if self.survival.needs_early_bp_refill():
            return False, "bp_low"

        ok_align, align_reason = self.survival.check_alignment_in_range()
        if not ok_align:
            return False, f"alignment_out_of_range:{align_reason}"

        return True, "ok"

    def _record_quest_completion(
        self,
        quest: dict[str, Any],
        rewards_text: Optional[str],
        *,
        xp_gained: Optional[int] = None,
        qp_gained: Optional[int] = None,
        gold_gained: Optional[int] = None,
        duration_sec: float = 60.0,
    ) -> None:
        if self.learning is not None:
            self.learning.record_quest_completion(
                quest_name=quest["name"],
                area=quest.get("target_area"),
                xp_gained=xp_gained,
                qp_gained=qp_gained,
                gold_gained=gold_gained,
                duration_sec=duration_sec,
                rewards_text=rewards_text,
            )
        else:
            from dod_bot_pkg.learning import LearningEngine

            vals = LearningEngine.parse_reward_values(rewards_text)
            self.db.record_quest_completion_reward(
                quest_name=quest["name"],
                area=quest.get("target_area"),
                xp_gained=int(xp_gained if xp_gained is not None else vals["xp"]),
                qp_gained=int(qp_gained if qp_gained is not None else vals["qp"]),
                gold_gained=int(gold_gained if gold_gained is not None else vals["gold"]),
                duration_sec=duration_sec,
                rewards_text=rewards_text,
            )

    async def request_clerk_quest(
        self,
        room_key: Optional[str] = None,
        *,
        mapper: Optional[Any] = None,
    ) -> dict[str, Any]:
        await self.ensure_quest_help_read()
        st = self.db.get_character_state()
        rk = room_key or st.get("room_key") or (mapper.current_room_key if mapper else None)
        if not rk:
            return {"accepted": False, "reason": "no_room_key"}

        ok_safe, safe_reason = self.can_accept_new_quest(st)
        if not ok_safe:
            return {"accepted": False, "reason": safe_reason}

        giver = self.db.get_quest_giver_by_room(rk)
        if not giver:
            return {"accepted": False, "reason": "no_clerk_in_room"}

        phrase = giver.get("requested_phrase") or extract_clerk_phrase(giver.get("trigger_text") or "")
        if not phrase:
            self.db.log_unknown_line(
                raw_ansi=giver.get("trigger_text") or "",
                plain_text=giver.get("trigger_text") or "",
                context_mode="quest_clerk_unparsed_phrase",
                room_vnum=st.get("room_vnum"),
            )
            return {"accepted": False, "reason": "unparseable_phrase"}

        cd_key = f"quest:clerk:{rk}"
        if self.gate.is_on_cooldown(cd_key):
            return {"accepted": False, "reason": "clerk_cooldown"}

        cmd = f"say {phrase}"
        try:
            res = await self.gate.send(cmd, cooldown_key=cd_key)
        except FailedActionError as exc:
            return {"accepted": False, "reason": str(exc)}

        if res.outcome != "ok":
            return {"accepted": False, "reason": res.failure_reason or res.outcome}

        raw_lines = [strip_ansi(l).rstrip() for l in res.lines if strip_ansi(l).strip()]
        raw_text = "\n".join(raw_lines).strip()
        if not raw_text:
            return {"accepted": False, "reason": "empty_assignment_response"}

        self.db.mark_quest_giver_used(rk)
        sample_res = self.record_and_learn_from_sample(
            raw_text,
            area=giver.get("area"),
            level=st.get("level"),
            outcome="assigned",
            sample_kind="assignment",
        )

        joined_one_line = " ".join(l.strip() for l in raw_lines)
        pq = self.parse_quest_entry(joined_one_line, default_status="pending")
        if pq is not None:
            qname = pq.name
            target_area = pq.target_area or giver.get("area")
            reqs = dict(pq.requirements)
            if sample_res.get("proposed_pattern_id"):
                reqs["proposed_pattern_id"] = sample_res["proposed_pattern_id"]
            unmatched_sample = not sample_res["matched"] and pq.pattern_id is None
            needs_rev = bool(pq.needs_review or unmatched_sample)
            rev_reason = (
                "no_matching_quest_pattern"
                if unmatched_sample
                else ("unclassified_quest_pattern" if pq.needs_review else None)
            )
            self.db.upsert_quest_record(
                qname,
                joined_one_line,
                status="needs_review" if needs_rev else "pending",
                objective_type=pq.objective_type,
                target_mob=pq.target_mob,
                target_item=pq.target_item,
                target_area=target_area,
                requirements=reqs,
                steps=pq.steps,
                rewards_text=pq.rewards_text,
                min_level=pq.min_level,
                raw_assignment_text=raw_text,
                quest_type="other" if unmatched_sample else pq.quest_type,
                source_type="clerk",
                giver_room_key=rk,
                needs_review=needs_rev,
                review_reason=rev_reason,
            )
        else:
            qname = joined_one_line[:140]
            reqs = {"raw_assignment_text": raw_text, "quest_type": "other"}
            if sample_res.get("proposed_pattern_id"):
                reqs["proposed_pattern_id"] = sample_res["proposed_pattern_id"]
            self.db.upsert_quest_record(
                qname,
                joined_one_line,
                status="needs_review",
                objective_type="general",
                target_area=giver.get("area"),
                requirements=reqs,
                steps=[{"step": "complete_objective", "target": "other", "done": False}],
                raw_assignment_text=raw_text,
                quest_type="other",
                source_type="clerk",
                giver_room_key=rk,
                needs_review=True,
                review_reason="unclassified_clerk_assignment",
            )
        return {
            "accepted": True,
            "quest": qname,
            "command": cmd,
            "raw_assignment_text": raw_text,
            "room_key": rk,
            "sample": sample_res,
        }

    async def refresh_quests(self) -> list[dict[str, Any]]:
        await self.ensure_quest_help_read()
        cd_key = "quests:list"
        if self.gate.is_on_cooldown(cd_key):
            return self.db.get_quests()
        try:
            res = await self.gate.send("quests", cooldown_key=cd_key)
        except FailedActionError:
            return self.db.get_quests()
        if res.outcome == "ok" and res.lines:
            self.parse_quests_output(res.lines)
        return self.db.get_quests()

    def _is_quest_command_verified(self, cmd_name: str) -> bool:
        """Check whether a MUD command or quest subcommand is confirmed in help_topics or command_registry."""
        low = cmd_name.strip().lower()
        confirmed = [str(c).lower() for c in (self._quest_help_rules.get("commands") or [])]
        if low in confirmed:
            return True
        for kw in ("quests", "quest", low.split()[0]):
            body = self.db.get_help_topic_body(kw)
            if body and re.search(rf"\b{re.escape(low)}\b", body.lower()):
                return True
        row = self.db.conn.execute(
            "SELECT 1 FROM command_registry WHERE LOWER(command_name) = LOWER(?) LIMIT 1",
            (low.split()[0],),
        ).fetchone()
        return row is not None

    def parse_quest_info_output(
        self,
        lines: list[str],
        *,
        quest_name: Optional[str] = None,
    ) -> dict[str, Any]:
        """Parse Questmaster `quest info` / `quest time` output and persist updates into `quests`."""
        clean_lines = [strip_ansi(l).strip() for l in lines if strip_ansi(l).strip()]
        joined = "\n".join(clean_lines)
        low = joined.lower()

        if "aren't on a quest" in low or "not currently on a quest" in low or "no active quest" in low:
            return {
                "active": False,
                "time_remaining": 0,
                "target_mob": None,
                "target_area": None,
                "room_hint": None,
                "target_item": None,
                "raw": joined,
            }

        time_remaining: Optional[int] = None
        m_tm = QUESTMASTER_TIME_RE.search(joined)
        if m_tm:
            hrs = int(m_tm.group("hours") or m_tm.group("hours2") or 0)
            mins = int(m_tm.group("mins") or m_tm.group("mins2") or 0)
            time_remaining = hrs * 60 + mins
        elif QUESTMASTER_LESS_MIN_RE.search(joined):
            time_remaining = 1

        target_mob: Optional[str] = None
        target_area: Optional[str] = None
        room_hint: Optional[str] = None
        target_item: Optional[str] = None
        return_npc: Optional[str] = None

        for line in clean_lines:
            m_mob = re.search(
                r"(?:quest\s+target\s+is|to\s+(?:slay|kill|defeat)|assigned\s+to\s+kill|target\s*:\s*)\s*(?:the\s+|an?\s+)?([A-Za-z0-9' ,-]{2,55}?)(?=\s+(?:in\s+the\s+general\s+area|located\s+in|within|near|at)\b|[.!?\n]|$)",
                line,
                re.IGNORECASE,
            )
            if m_mob and not target_mob:
                target_mob = self._clean_entity_value(m_mob.group(1).split(",")[0])

            m_area = re.search(
                r"(?:in\s+the\s+general\s+area\s+of|general\s+area\s*:\s*|located\s+in\s+(?:the\s+)?|within\s+(?:the\s+)?)\s*([A-Z][A-Za-z0-9' -]{2,50}?)(?=\s+(?:look\s+for|near|around)\b|[.!?\n]|$)",
                line,
                re.IGNORECASE,
            )
            if m_area and not target_area:
                target_area = m_area.group(1).strip().strip(".,;'\"")

            m_hint = re.search(
                r"(?:room\s+hint\s*:\s*|look\s+(?:for\s+it\s+|for\s+them\s+|around\s+)?(?:in|at|near)\s+(?:the\s+)?|last\s+seen\s+(?:in|at|near)\s+(?:the\s+)?|in\s+the\s+vicinity\s+of\s+(?:the\s+)?)\s*([A-Za-z0-9' -]{3,60}?)(?=\s+(?:in\s+the\s+general\s+area|within)\b|[.!?\n]|$)",
                line,
                re.IGNORECASE,
            )
            if m_hint and not room_hint:
                room_hint = m_hint.group(1).strip().strip(".,;'\"")

            m_item = re.search(
                r"(?:recover|retrieve|find|bring\s+back)\s+(?:the\s+|an?\s+)?([A-Za-z0-9' -]{2,50}?)(?=\s+(?:from|in|within|and\s+return)\b|[.!?\n]|$)",
                line,
                re.IGNORECASE,
            )
            if m_item and not target_item and "quest" not in m_item.group(1).lower():
                target_item = self._clean_entity_value(m_item.group(1))

            m_ret = RETURN_TO_NPC_RE.search(line)
            if m_ret and not return_npc:
                return_npc = self._clean_entity_value(m_ret.group("npc"))

        almost_done = bool(
            "almost completed your quest" in low
            or "return to the questmaster" in low
            or "ready to complete" in low
        )

        # Match existing active quest (explicit quest_name, questmaster quest, or in_progress quest)
        target_q: Optional[dict[str, Any]] = self.db.get_quest(quest_name) if quest_name else None
        if target_q is None:
            for q in self.db.get_quests():
                if str(q.get("status") or "").lower() in ("pending", "in_progress"):
                    if str(q.get("source_type") or "") == "questmaster":
                        target_q = q
                        break
                    if target_mob and target_mob.lower() in str(q.get("target_mob") or q.get("name") or "").lower():
                        target_q = q
                        break
                    if target_q is None:
                        target_q = q

        if target_q is not None:
            req = self._quest_requirements(target_q)
            if time_remaining is not None:
                req["time_remaining"] = time_remaining
            if room_hint:
                req["room_hint"] = room_hint
                req.setdefault("target_room", room_hint)
            if target_mob:
                req["target_mob"] = target_mob
            if target_area:
                req["target_area"] = target_area
            if target_item:
                req["target_item"] = target_item
            if return_npc or almost_done:
                req["return_npc"] = return_npc or req.get("return_npc") or "questmaster"
                req["requires_turn_in"] = True

            steps = self._load_quest_steps(target_q)
            if almost_done:
                if not any(s.get("step") == "turn_in" for s in steps):
                    steps.append({"step": "turn_in", "npc": req.get("return_npc") or "questmaster", "done": False})
                for s in steps:
                    if s.get("step") != "turn_in":
                        s["done"] = True
            self.db.update_quest_status(
                target_q["name"],
                "in_progress" if almost_done else str(target_q.get("status") or "in_progress"),
                requirements=req,
                steps=steps,
                target_mob=target_mob,
                target_item=target_item,
                target_area=target_area,
                time_remaining=time_remaining,
                room_hint=room_hint,
            )
        elif target_mob or target_item or target_area:
            q_title = (
                f"Questmaster: {target_mob or target_item}"
                + (f" in {target_area}" if target_area else "")
            )
            pq = self.parse_quest_entry(" ".join(clean_lines), default_status="in_progress")
            reqs = dict(pq.requirements) if pq else {}
            if room_hint:
                reqs["room_hint"] = room_hint
                reqs.setdefault("target_room", room_hint)
            if time_remaining is not None:
                reqs["time_remaining"] = time_remaining
            if return_npc or almost_done:
                reqs["return_npc"] = return_npc or "questmaster"
                reqs["requires_turn_in"] = True
            steps = self._build_steps_for_quest(
                objective_type="slay" if target_mob else ("find_item" if target_item else "explore"),
                quest_type="kill_mob" if target_mob else ("fetch_item" if target_item else "visit_location"),
                target_area=target_area,
                target_mob=target_mob,
                target_item=target_item,
                target_room=room_hint,
                return_npc=reqs.get("return_npc"),
                requires_turn_in=bool(reqs.get("requires_turn_in")),
                status="in_progress",
            )
            self.db.upsert_quest_record(
                q_title,
                joined,
                status="in_progress",
                objective_type=reqs.get("objective_type") or ("slay" if target_mob else "find_item"),
                target_mob=target_mob,
                target_item=target_item,
                target_area=target_area,
                requirements=reqs,
                steps=steps,
                raw_assignment_text=joined,
                quest_type=reqs.get("quest_type") or ("kill_mob" if target_mob else "fetch_item"),
                source_type="questmaster",
                time_remaining=time_remaining,
                room_hint=room_hint,
            )
            quest_name = q_title

        return {
            "active": True,
            "quest": (target_q["name"] if target_q else quest_name),
            "almost_completed": almost_done,
            "time_remaining": time_remaining,
            "target_mob": target_mob,
            "target_area": target_area,
            "room_hint": room_hint,
            "target_item": target_item,
            "return_npc": return_npc,
            "raw": joined,
        }

    async def query_quest_info(self, *, quest_name: Optional[str] = None) -> dict[str, Any]:
        await self.ensure_quest_help_read()
        cmd = "quest info" if self._is_quest_command_verified("quest info") else (
            "quest time" if self._is_quest_command_verified("quest time") else None
        )
        if not cmd:
            return {"ok": False, "reason": "quest_info_not_verified_in_help"}
        cd_key = f"quests:{cmd.replace(' ', '_')}"
        if self.gate.is_on_cooldown(cd_key):
            return {"ok": False, "reason": "quest_info_cooldown"}
        try:
            res = await self.gate.send(cmd, cooldown_key=cd_key)
        except FailedActionError as exc:
            return {"ok": False, "reason": str(exc)}
        if res.outcome != "ok":
            return {"ok": False, "reason": res.failure_reason or res.outcome}
        parsed = self.parse_quest_info_output(res.lines, quest_name=quest_name)
        return {"ok": True, "command": cmd, **parsed}

    async def query_quest_time(self, *, quest_name: Optional[str] = None) -> dict[str, Any]:
        await self.ensure_quest_help_read()
        cmd = "quest time" if self._is_quest_command_verified("quest time") else (
            "quest info" if self._is_quest_command_verified("quest info") else None
        )
        if not cmd:
            return {"ok": False, "reason": "quest_time_not_verified_in_help"}
        cd_key = f"quests:{cmd.replace(' ', '_')}"
        if self.gate.is_on_cooldown(cd_key):
            return {"ok": False, "reason": "quest_time_cooldown"}
        try:
            res = await self.gate.send(cmd, cooldown_key=cd_key)
        except FailedActionError as exc:
            return {"ok": False, "reason": str(exc)}
        if res.outcome != "ok":
            return {"ok": False, "reason": res.failure_reason or res.outcome}
        parsed = self.parse_quest_info_output(res.lines, quest_name=quest_name)
        return {"ok": True, "command": cmd, **parsed}

    def find_nearest_safe_quest_acceptor(
        self,
        player_state: Optional[dict[str, Any]] = None,
        *,
        mapper: Optional[Any] = None,
        area_readiness: Optional[Any] = None,
    ) -> Optional[dict[str, Any]]:
        """Find the nearest safe, reachable quest clerk (with phrase) or verified questmaster."""
        st = player_state or self.db.get_character_state()
        ok_accept, _ = self.can_accept_new_quest(st)
        if not ok_accept:
            return None

        cur_key = st.get("room_key") or (mapper.current_room_key if mapper is not None else None)
        char_lvl = int(st["level"]) if st.get("level") is not None else None
        safe_lvl = (
            mapper._safe_level_limit()
            if (mapper is not None and hasattr(mapper, "_safe_level_limit"))
            else (char_lvl + 2 if char_lvl is not None else None)
        )
        qm_verified = self._is_quest_command_verified("quest request")

        open_quests = [
            q
            for q in self.db.get_quests()
            if str(q.get("status") or "").lower() in ("pending", "in_progress")
        ]
        open_clerk_rooms = {
            str(q.get("giver_room_key"))
            for q in open_quests
            if q.get("giver_room_key") and str(q.get("source_type") or "") == "clerk"
        }
        has_open_qm = any(str(q.get("source_type") or "") == "questmaster" for q in open_quests)

        # Collect candidate rooms from quest_givers + questmaster mob_spawns
        room_candidates: dict[str, dict[str, Any]] = {}
        for g in self.db.get_quest_givers():
            rk = str(g.get("room_key") or "")
            if rk:
                room_candidates[rk] = dict(g)
        if qm_verified and not has_open_qm:
            for sr in self.db.conn.execute(
                """
                SELECT DISTINCT ms.room_key, ms.mob_name, ms.area
                FROM mob_spawns ms
                WHERE LOWER(ms.mob_name) LIKE '%questmaster%'
                   OR LOWER(ms.mob_name) LIKE '%quest master%'
                """
            ).fetchall():
                rk = str(sr["room_key"] or "")
                if rk and rk not in room_candidates:
                    room_candidates[rk] = {
                        "room_key": rk,
                        "mob_name": str(sr["mob_name"]),
                        "area": str(sr["area"] or ""),
                        "requested_phrase": None,
                    }

        best: Optional[dict[str, Any]] = None
        for rk, g in room_candidates.items():
            rm = self.db.get_room(rk)
            if not rm:
                continue
            if int(rm.get("dangerous") or 0) == 1 or int(rm.get("aggro_on_entry") or 0) == 1:
                continue
            area = str(rm.get("area") or g.get("area") or "")
            if area_readiness is not None and area:
                try:
                    if not area_readiness.evaluate_area_for_mapping(area).safe:
                        continue
                except Exception:
                    pass

            mob_name = str(g.get("mob_name") or "")
            phrase = g.get("requested_phrase")
            is_qm = "questmaster" in mob_name.lower() or "quest master" in mob_name.lower()

            mode: Optional[str] = None
            if phrase:
                if rk in open_clerk_rooms:
                    continue
                if self.gate.is_on_cooldown(f"quest:clerk:{rk}"):
                    continue
                mode = "clerk"
            elif is_qm and qm_verified and not has_open_qm:
                if self.gate.is_on_cooldown(f"quest:questmaster_request:{rk}"):
                    continue
                mode = "questmaster"
            else:
                continue

            if cur_key and rk != cur_key:
                path = find_shortest_path(
                    self.db,
                    cur_key,
                    rk,
                    max_safe_level=safe_lvl,
                    avoid_dangerous=True,
                    char_level=char_lvl,
                    now_utc=self._now_utc(),
                )
                if path is None:
                    continue
            else:
                if not cur_key:
                    continue
                path = []

            cand = {
                "mode": mode,
                "room_key": rk,
                "mob_name": mob_name or ("questmaster" if mode == "questmaster" else "quest clerk"),
                "phrase": phrase,
                "area": area,
                "title": rm.get("title"),
                "path": path,
                "path_len": len(path),
            }
            if best is None or cand["path_len"] < best["path_len"]:
                best = cand
                if best["path_len"] == 0:
                    return best
        return best

    async def request_questmaster_quest(self, *, room_key: Optional[str] = None) -> dict[str, Any]:
        await self.ensure_quest_help_read()
        if not self._is_quest_command_verified("quest request"):
            return {"accepted": False, "reason": "quest_request_not_verified_in_help"}
        st = self.db.get_character_state()
        ok_safe, safe_reason = self.can_accept_new_quest(st)
        if not ok_safe:
            return {"accepted": False, "reason": safe_reason}
        rk = room_key or st.get("room_key")
        cd_key = f"quest:questmaster_request:{rk or 'room'}"
        if self.gate.is_on_cooldown(cd_key):
            return {"accepted": False, "reason": "quest_request_cooldown"}
        try:
            res = await self.gate.send("quest request", cooldown_key=cd_key)
        except FailedActionError as exc:
            return {"accepted": False, "reason": str(exc)}
        if res.outcome != "ok":
            return {"accepted": False, "reason": res.failure_reason or res.outcome}
        raw_lines = [strip_ansi(l).rstrip() for l in res.lines if strip_ansi(l).strip()]
        raw_text = "\n".join(raw_lines).strip()
        if not raw_text:
            return {"accepted": False, "reason": "empty_questmaster_response"}
        if any(w in raw_text.lower() for w in ("haven't finished", "come back", "wait", "cooldown", "already on a quest")):
            return {"accepted": False, "reason": raw_text}

        joined_one_line = " ".join(l.strip() for l in raw_lines)
        pq = self.parse_quest_entry(joined_one_line, default_status="pending")
        info_parsed = self.parse_quest_info_output(raw_lines)
        qname = pq.name if pq else (
            f"Questmaster: {info_parsed.get('target_mob') or info_parsed.get('target_item') or joined_one_line[:80]}"
        )
        t_mob = (pq.target_mob if pq else None) or info_parsed.get("target_mob")
        t_item = (pq.target_item if pq else None) or info_parsed.get("target_item")
        t_area = (pq.target_area if pq else None) or info_parsed.get("target_area")
        r_hint = info_parsed.get("room_hint")
        t_rem = info_parsed.get("time_remaining")
        reqs = dict(pq.requirements) if pq else {"quest_type": "kill_mob" if t_mob else ("fetch_item" if t_item else "other")}
        if r_hint:
            reqs["room_hint"] = r_hint
            reqs.setdefault("target_room", r_hint)
        if t_rem is not None:
            reqs["time_remaining"] = t_rem
        reqs.setdefault("return_npc", "questmaster")
        reqs["requires_turn_in"] = True

        qtype = pq.quest_type if pq else reqs["quest_type"]
        steps = self._build_steps_for_quest(
            objective_type=(pq.objective_type if pq else ("slay" if t_mob else "find_item")),
            quest_type=qtype,
            target_area=t_area,
            target_mob=t_mob,
            target_item=t_item,
            target_npc=(pq.target_npc if pq else None),
            target_room=(pq.target_room if pq else r_hint),
            target_count=(pq.target_count if pq else 1),
            target_phrase=(pq.target_phrase if pq else None),
            return_npc=reqs.get("return_npc"),
            requires_turn_in=True,
            status="pending",
        )
        self.db.upsert_quest_record(
            qname,
            joined_one_line,
            status="pending",
            objective_type=pq.objective_type if pq else "slay",
            target_mob=t_mob,
            target_item=t_item,
            target_area=t_area,
            requirements=reqs,
            steps=steps,
            rewards_text=pq.rewards_text if pq else None,
            min_level=pq.min_level if pq else None,
            raw_assignment_text=raw_text,
            quest_type=qtype,
            source_type="questmaster",
            giver_room_key=rk,
            needs_review=False if (t_mob or t_item or t_area) else True,
            review_reason=None if (t_mob or t_item or t_area) else "unparsed_questmaster_assignment",
            time_remaining=t_rem,
            room_hint=r_hint,
            quest_stage="questmaster_accepted",
        )
        return {
            "accepted": True,
            "quest": qname,
            "command": "quest request",
            "target_mob": t_mob,
            "target_area": t_area,
            "room_hint": r_hint,
            "time_remaining": t_rem,
        }

    async def complete_questmaster_quest(self, quest_name: Optional[str] = None) -> dict[str, Any]:
        await self.ensure_quest_help_read()
        if not self._is_quest_command_verified("quest complete"):
            return {"completed": False, "reason": "quest_complete_not_verified_in_help"}
        cd_key = f"quest:questmaster_complete:{(quest_name or 'active').lower()}"
        try:
            res = await self.gate.send("quest complete", cooldown_key=cd_key)
        except FailedActionError as exc:
            return {"completed": False, "reason": str(exc)}
        if res.outcome != "ok":
            return {"completed": False, "reason": res.failure_reason or res.outcome}
        joined = "\n".join(strip_ansi(l) for l in res.lines)
        if AUTHORITATIVE_NOT_COMPLETE_RE.search(joined):
            return {"completed": False, "reason": joined, "lines": res.lines}
        success = bool(
            QUEST_COMPLETE_RE.search(joined)
            or QUESTMASTER_COMPLETE_CONFIRM_RE.search(joined)
        )
        qrow = self.db.get_quest(quest_name) if quest_name else None
        if qrow is None:
            for q in self.db.get_quests():
                if str(q.get("status") or "").lower() in ("in_progress", "pending"):
                    qrow = q
                    break
        if not success:
            if qrow is not None:
                self.db.update_quest_status(
                    qrow["name"],
                    qrow.get("status") or "in_progress",
                    quest_stage="command_sent",
                )
            return {
                "completed": False,
                "quest": qrow["name"] if qrow else quest_name,
                "command": "quest complete",
                "reason": "awaiting_authoritative_completion",
                "lines": res.lines,
            }
        rew = self._extract_reward_from_text(joined, qrow.get("rewards_text") if qrow else None) or "questmaster_completed"
        if qrow is not None:
            parsed_nums = self._extract_numeric_rewards(joined)
            self._complete_quest(
                qrow,
                rewards_text=rew,
                xp_gained=parsed_nums["xp"] or None,
                glory_gained=parsed_nums["glory"] or None,
                qp_gained=parsed_nums["qp"] or None,
                gold_gained=parsed_nums["gold"] or None,
            )
        return {"completed": True, "quest": qrow["name"] if qrow else quest_name, "command": "quest complete", "rewards": rew, "lines": res.lines}

    def plan_catalog_quest(
        self,
        catalog_entry: dict[str, Any],
        *,
        player_state: Optional[dict[str, Any]] = None,
    ) -> Optional[dict[str, Any]]:
        """Materialize an eligible quest_catalog entry into an actionable multi-step `quests` record."""
        if not catalog_entry or not int(catalog_entry.get("puzzle_solvable", 1)):
            return None
        title = str(catalog_entry.get("title") or catalog_entry.get("keyword") or "").strip()
        if not title:
            return None
        st = player_state or self.db.get_character_state()

        existing = self.db.get_quest(title) or self.db.get_quest(str(catalog_entry.get("keyword") or ""))
        if existing:
            ex_status = str(existing.get("status") or "").lower()
            if ex_status in ("completed", "blocked", "abandoned", "needs_review") or int(
                existing.get("needs_review") or 0
            ) == 1:
                return None
            if ex_status in ("pending", "in_progress"):
                return existing

        hints = self.catalog.extract_catalog_action_hints(catalog_entry)
        linked_areas: list[str] = list(hints.get("linked_areas") or [])
        linked_rooms: list[dict[str, Any]] = list(hints.get("linked_rooms") or [])
        linked_mobs: list[str] = list(hints.get("linked_mobs") or [])
        story = str(catalog_entry.get("story_text") or "").strip()
        puzzle_type = str(catalog_entry.get("puzzle_type") or "none")
        puzzle_note = str(catalog_entry.get("puzzle_note") or "")
        eq_note = str(catalog_entry.get("equipment_note") or "")

        pq = self.parse_quest_entry(story, default_status="pending") if story else None
        target_area = (pq.target_area if pq else None) or (linked_areas[0] if linked_areas else None)
        if not target_area and linked_rooms and linked_rooms[0].get("area"):
            target_area = str(linked_rooms[0]["area"])
        target_mob = (pq.target_mob if pq else None) or (linked_mobs[0] if linked_mobs else None)
        target_item = pq.target_item if pq else None
        target_npc = pq.target_npc if pq else None
        target_room = (pq.target_room if pq else None) or (
            str(linked_rooms[0]["title"]) if linked_rooms and linked_rooms[0].get("title") else None
        )
        target_phrase = pq.target_phrase if pq else None
        target_count = int(pq.target_count if pq else 1)

        # Detect scripted ask / lever cues inside story_text
        scripted_actions: list[dict[str, Any]] = []
        m_ask = SCRIPTED_ASK_RE.search(story)
        if m_ask:
            scripted_actions.append(
                {
                    "action": "ask",
                    "npc": self._clean_entity_value(m_ask.group("npc")),
                    "topic": m_ask.group("topic").strip(),
                }
            )
        m_lev = SCRIPTED_LEVER_RE.search(story)
        if m_lev:
            scripted_actions.append(
                {
                    "action": "lever",
                    "verb": m_lev.group("verb").lower(),
                    "object": m_lev.group("obj").strip(),
                }
            )

        riddle_q = (pq.requirements.get("riddle_question") if pq else None)
        if not riddle_q and (puzzle_type == "riddle" or "riddle" in f"{story} {puzzle_note}".lower()):
            m_rid = RIDDLE_QUESTION_RE.search(story)
            if m_rid:
                riddle_q = (m_rid.group("q1") or m_rid.group("q2") or m_rid.group("q3") or "").strip()

        qtype = pq.quest_type if pq and pq.quest_type != "other" else "other"
        if qtype == "other":
            if target_mob:
                qtype = "kill_mob"
            elif target_item:
                qtype = "fetch_item"
            elif puzzle_type == "riddle" or riddle_q:
                qtype = "riddle"
            elif target_room or target_area or linked_rooms or linked_areas:
                qtype = "visit_location"

        objective_type = pq.objective_type if pq and pq.objective_type != "general" else (
            "slay" if qtype in ("kill_mob", "kill_n_mobs") else (
                "find_item" if qtype in ("fetch_item", "collect_items") else (
                    "riddle" if qtype == "riddle" else "explore"
                )
            )
        )

        # Cannot plan an actionable quest without at least one concrete target/area/room/script
        if qtype == "other" and not (linked_areas or linked_rooms or linked_mobs or scripted_actions):
            return None

        steps: list[dict[str, Any]] = []
        if target_room or target_area or linked_rooms or linked_areas:
            steps.append(
                {
                    "step": "travel_location",
                    "target": target_room or target_area,
                    "area": target_area,
                    "done": False,
                }
            )
        if puzzle_type in ("hidden_discovery", "riddle") or linked_areas or linked_rooms or scripted_actions:
            steps.append({"step": "check_hidden_discoveries", "target": target_area or "", "done": False})
        for sa in scripted_actions:
            steps.append({"step": "scripted_interaction", **sa, "done": False})
        if puzzle_type == "riddle" or riddle_q:
            steps.append({"step": "riddle", "question": riddle_q or "", "done": False})
        if target_mob:
            steps.append({"step": "kill_target", "target": target_mob, "count": target_count, "progress": 0, "done": False})
        if target_item and qtype in ("fetch_item", "collect_items", "deliver_item"):
            steps.append({"step": "acquire_item", "target": target_item, "count": target_count, "progress": 0, "done": False})
        if target_phrase and qtype == "speak_phrase":
            steps.append({"step": "speak_phrase", "npc": target_npc, "phrase": target_phrase, "done": False})
        if qtype == "visit_location" and not target_mob and not target_item and puzzle_type != "riddle" and not scripted_actions:
            steps.append({"step": "visit_location", "room": target_room, "area": target_area, "done": False})
        if pq and (pq.requirements.get("requires_turn_in") or pq.requirements.get("return_npc")):
            steps.append(
                {
                    "step": "turn_in",
                    "npc": pq.requirements.get("return_npc") or target_npc,
                    "item": target_item,
                    "done": False,
                }
            )

        min_lvl = (
            int(catalog_entry["suggested_level"])
            if catalog_entry.get("suggested_level") is not None
            else (pq.min_level if pq else None)
        )
        reqs: dict[str, Any] = {
            "objective_type": objective_type,
            "quest_type": qtype,
            "target_mob": target_mob,
            "target_item": target_item,
            "target_npc": target_npc,
            "target_room": target_room,
            "target_area": target_area,
            "target_count": target_count,
            "progress_count": 0,
            "target_phrase": target_phrase,
            "riddle_question": riddle_q,
            "catalog_keyword": catalog_entry.get("keyword"),
            "linked_areas": linked_areas,
            "linked_rooms": linked_rooms,
            "linked_mobs": linked_mobs,
            "puzzle_type": puzzle_type,
            "equipment_note": eq_note or None,
        }
        if pq and pq.requirements.get("return_npc"):
            reqs["return_npc"] = pq.requirements["return_npc"]
            reqs["requires_turn_in"] = True

        rew_summary = (pq.rewards_text if pq else None) or (
            f"QP={catalog_entry.get('quest_points_rating')}, Equip={catalog_entry.get('equipment_rating')}"
            if catalog_entry.get("quest_points_rating") or catalog_entry.get("equipment_rating")
            else None
        )
        self.db.upsert_quest_record(
            title,
            story or title,
            status="pending",
            objective_type=objective_type,
            target_mob=target_mob,
            target_item=target_item,
            target_area=target_area,
            requirements=reqs,
            steps=steps,
            rewards_text=rew_summary,
            min_level=min_lvl,
            raw_assignment_text=story or title,
            quest_type=qtype,
            source_type="catalog",
            needs_review=False,
        )
        qrow = self.db.get_quest(title)
        if qrow is None:
            return None
        safe, _why, _ab = self.evaluate_quest_safety(qrow, st)
        if not safe:
            return None
        return qrow

    # ------------------------------------------------------------------
    # 2. Data-Driven Quest Classification, Entity Extraction & Step Builder
    # ------------------------------------------------------------------
    @staticmethod
    def _clean_entity_value(val: Optional[str]) -> Optional[str]:
        if not val:
            return None
        cleaned = str(val).strip().strip("\"'.,!?;:")
        cleaned = re.sub(r"^(?:the|an?)\s+", "", cleaned, flags=re.IGNORECASE).strip()
        return cleaned or None

    def classify_and_extract_quest(self, text: str) -> dict[str, Any]:
        """Classify quest text and extract entities using `quest_patterns` DB rows."""
        clean = strip_ansi(text).strip()
        # Strip leading speech wrapper if present so clerk speech parses uniformly
        body = re.sub(
            r"^.*?\b(?:says?|asks?|tells?\s+you)\b[,:\s]*['\"]?",
            "",
            clean,
            count=1,
            flags=re.IGNORECASE,
        ).strip().rstrip("'\"")
        if not body:
            body = clean

        patterns = self.db.get_quest_patterns(include_unverified=False)
        for pat in patterns:
            try:
                rx = re.compile(pat["pattern_regex"], re.IGNORECASE)
            except re.error:
                continue
            m = rx.search(body) or rx.search(clean)
            if not m:
                continue
            groups_map = json.loads(pat.get("entity_groups_json") or "{}")
            entities: dict[str, Any] = {
                "mob": None,
                "item": None,
                "npc": None,
                "area": None,
                "room": None,
                "count": 1,
                "phrase": None,
            }
            for ent_key, grp_ref in groups_map.items():
                raw_val: Optional[str] = None
                try:
                    raw_val = m.group(grp_ref)
                except IndexError:
                    raw_val = None
                if not raw_val:
                    continue
                if ent_key == "count":
                    try:
                        entities["count"] = max(1, int(raw_val))
                    except ValueError:
                        pass
                elif ent_key == "phrase":
                    entities["phrase"] = raw_val.strip().strip("'\"")
                elif ent_key == "npc2":
                    if not entities["npc"]:
                        entities["npc"] = self._clean_entity_value(raw_val)
                elif ent_key == "area":
                    entities["area"] = str(raw_val).strip().strip(".,;'\"")
                elif ent_key == "room":
                    entities["room"] = str(raw_val).strip().strip(".,;'\"")
                else:
                    entities[ent_key] = self._clean_entity_value(raw_val)

            # Ensure area extraction fallback if pattern didn't capture area explicitly
            if not entities["area"]:
                m_area = AREA_CLAUSE_RE.search(body)
                if m_area:
                    entities["area"] = m_area.group(1).strip().rstrip(".,;'\"")

            return {
                "quest_type": pat["quest_type"],
                "pattern_id": pat["id"],
                "entities": entities,
                "needs_review": False,
            }

        return {
            "quest_type": "other",
            "pattern_id": None,
            "entities": {
                "mob": None,
                "item": None,
                "npc": None,
                "area": None,
                "room": None,
                "count": 1,
                "phrase": None,
            },
            "needs_review": True,
        }

    def _build_steps_for_quest(
        self,
        *,
        objective_type: str,
        quest_type: str = "other",
        target_area: Optional[str] = None,
        target_mob: Optional[str] = None,
        target_item: Optional[str] = None,
        target_npc: Optional[str] = None,
        target_room: Optional[str] = None,
        target_count: int = 1,
        target_phrase: Optional[str] = None,
        riddle_question: Optional[str] = None,
        return_npc: Optional[str] = None,
        requires_turn_in: bool = False,
        status: str = "pending",
    ) -> list[dict[str, Any]]:
        done_flag = status == "completed"
        steps: list[dict[str, Any]] = []
        if target_room or target_area:
            steps.append(
                {
                    "step": "travel_location",
                    "target": target_room or target_area,
                    "area": target_area,
                    "done": done_flag,
                }
            )
        steps.append({"step": "check_hidden_discoveries", "target": target_area or "", "done": done_flag})

        if riddle_question:
            steps.append(
                {
                    "step": "riddle",
                    "question": riddle_question,
                    "done": done_flag,
                }
            )

        if quest_type in ("kill_mob", "kill_n_mobs") or (target_mob and quest_type == "other"):
            steps.append(
                {
                    "step": "kill_target",
                    "target": target_mob,
                    "count": int(target_count),
                    "progress": int(target_count) if done_flag else 0,
                    "done": done_flag,
                }
            )
        elif quest_type in ("fetch_item", "collect_items"):
            if target_mob:
                steps.append(
                    {
                        "step": "kill_target",
                        "target": target_mob,
                        "count": int(target_count),
                        "progress": int(target_count) if done_flag else 0,
                        "done": done_flag,
                    }
                )
            steps.append(
                {
                    "step": "acquire_item",
                    "target": target_item,
                    "count": int(target_count),
                    "progress": int(target_count) if done_flag else 0,
                    "done": done_flag,
                }
            )
        elif quest_type == "deliver_item":
            if target_item:
                steps.append({"step": "acquire_item", "target": target_item, "count": 1, "done": done_flag})
            steps.append(
                {
                    "step": "deliver_item",
                    "item": target_item,
                    "npc": target_npc,
                    "done": done_flag,
                }
            )
        elif quest_type == "speak_phrase":
            steps.append(
                {
                    "step": "speak_phrase",
                    "npc": target_npc,
                    "phrase": target_phrase,
                    "done": done_flag,
                }
            )
        elif quest_type == "visit_location":
            steps.append(
                {
                    "step": "visit_location",
                    "room": target_room,
                    "area": target_area,
                    "done": done_flag,
                }
            )
        elif quest_type == "riddle" or riddle_question:
            if not any(s["step"] == "riddle" for s in steps):
                steps.append({"step": "riddle", "question": riddle_question or "", "done": done_flag})
        else:
            if target_item:
                steps.append({"step": "acquire_item", "target": target_item, "count": 1, "done": done_flag})
            if target_mob:
                steps.append({"step": "kill_target", "target": target_mob, "count": 1, "done": done_flag})
            if not target_mob and not target_item:
                steps.append({"step": "complete_objective", "target": objective_type, "done": done_flag})

        if requires_turn_in or return_npc:
            steps.append(
                {
                    "step": "turn_in",
                    "npc": return_npc or target_npc,
                    "item": target_item,
                    "done": done_flag,
                }
            )
        return steps

    def parse_quest_entry(
        self, text: str, *, default_status: str = "pending", in_table: bool = False
    ) -> Optional[ParsedQuest]:
        clean = strip_ansi(text).strip()
        if not clean or DECORATIVE_LINE_RE.match(clean) or QUEST_TABLE_HEADER_RE.match(clean):
            return None

        status = default_status
        body = clean
        table_area: Optional[str] = None
        if (
            "|" in clean
            and not clean.startswith("|")
            and not clean.endswith("|")
            and not clean.lower().startswith("syntax:")
        ):
            parts = [p.strip() for p in clean.split("|")]
            if len(parts) == 3 and parts[0]:
                comp_low = parts[2].lower()
                if comp_low in (
                    "yes",
                    "y",
                    "true",
                    "done",
                    "complete",
                    "completed",
                    "no",
                    "n",
                    "false",
                    "incomplete",
                    "in progress",
                    "pending",
                ):
                    body = parts[0]
                    if parts[1] and parts[1].lower() not in ("unknown", "none", "n/a", "-"):
                        table_area = parts[1]
                    if comp_low in ("yes", "y", "true", "done", "complete", "completed"):
                        status = "completed"
                    elif comp_low == "in progress":
                        status = "in_progress"
                    else:
                        status = "pending"
            elif len(parts) == 2 and in_table and parts[0]:
                body = parts[0]
                if parts[1] and parts[1].lower() not in ("unknown", "none", "n/a", "-"):
                    table_area = parts[1]

        m_tag = STATUS_TAG_RE.search(body)
        if m_tag:
            tag = (m_tag.group(1) or m_tag.group(2) or "").lower()
            if tag in ("completed", "done"):
                status = "completed"
            elif tag in ("in progress", "active"):
                status = "in_progress"
            elif tag == "pending":
                status = "pending"
            body = body[: m_tag.start()].strip()

        rewards_text: Optional[str] = None
        m_rew = REWARD_RE.search(body)
        if m_rew:
            rewards_text = m_rew.group(1).strip().strip(".'\"")
            body = body[: m_rew.start()].strip(" -|.")
        else:
            m_for_rew = FOR_REWARD_RE.search(body)
            if m_for_rew:
                rewards_text = m_for_rew.group(1).strip().strip(".'\"")
        body = body.strip(" -|.")

        classified = self.classify_and_extract_quest(body)
        quest_type = classified["quest_type"]
        ent = classified["entities"]
        pattern_id = classified["pattern_id"]

        target_area = ent.get("area")
        if not target_area:
            m_area = AREA_CLAUSE_RE.search(body)
            if m_area:
                target_area = m_area.group(1).strip().rstrip(".,;'\"")
        if not target_area and table_area:
            target_area = table_area

        target_mob = ent.get("mob")
        mob_descriptor: Optional[str] = None
        m_slay = SLAY_CLAUSE_RE.search(body)
        if m_slay:
            if not target_mob:
                target_mob = m_slay.group(1).strip()
            tail = body[m_slay.end() :].strip()
            m_desc = re.match(r"^,?\s*(the\s+[^.!]+?)(?:\s+(?:within|inside|in)\b|[.!]|$)", tail, re.IGNORECASE)
            if m_desc:
                mob_descriptor = m_desc.group(1).strip()

        target_item = ent.get("item")
        if not target_item:
            m_item = FIND_ITEM_CLAUSE_RE.search(body)
            if m_item:
                cand_item = m_item.group(1).strip()
                if target_mob is None or cand_item.lower() != target_mob.lower():
                    target_item = cand_item

        target_npc = ent.get("npc")
        target_room = ent.get("room")
        target_count = int(ent.get("count") or 1)
        target_phrase = ent.get("phrase")

        m_lvl = LEVEL_REQ_RE.search(body)
        min_level = int(m_lvl.group(1)) if m_lvl else None

        return_npc: Optional[str] = None
        requires_turn_in = False
        m_ret = RETURN_TO_NPC_RE.search(body)
        if m_ret:
            return_npc = self._clean_entity_value(m_ret.group("npc"))
            requires_turn_in = True
        elif RETURN_BACK_CLAUSE_RE.search(body):
            requires_turn_in = True

        riddle_question: Optional[str] = None
        m_rid = RIDDLE_QUESTION_RE.search(body)
        if m_rid:
            riddle_question = (m_rid.group("q1") or m_rid.group("q2") or m_rid.group("q3") or "").strip()

        if quest_type in ("kill_mob", "kill_n_mobs"):
            objective_type = "slay"
        elif quest_type in ("fetch_item", "collect_items"):
            objective_type = "find_item"
        elif quest_type == "deliver_item":
            objective_type = "deliver"
        elif quest_type == "speak_phrase":
            objective_type = "speak"
        elif quest_type == "visit_location":
            objective_type = "explore"
        elif target_mob:
            objective_type = "slay"
            quest_type = "kill_n_mobs" if target_count > 1 else "kill_mob"
        elif target_item:
            objective_type = "find_item"
            quest_type = "collect_items" if target_count > 1 else "fetch_item"
        elif target_area:
            objective_type = "explore"
            quest_type = "visit_location"
        elif riddle_question:
            objective_type = "riddle"
            quest_type = "riddle"
        else:
            objective_type = "general"

        needs_review = quest_type == "other"
        if not (target_mob or target_item or target_npc or target_room or target_area or target_phrase or rewards_text or riddle_question):
            return None

        requirements: dict[str, Any] = {
            "objective_type": objective_type,
            "quest_type": quest_type,
            "pattern_id": pattern_id,
            "target_mob": target_mob,
            "mob_descriptor": mob_descriptor,
            "target_item": target_item,
            "target_npc": target_npc,
            "target_room": target_room,
            "target_area": target_area,
            "target_count": target_count,
            "progress_count": target_count if status == "completed" else 0,
            "target_phrase": target_phrase,
            "riddle_question": riddle_question,
            "return_npc": return_npc,
            "requires_turn_in": requires_turn_in,
            "rewards_text": rewards_text,
            "min_level": min_level,
        }
        steps = self._build_steps_for_quest(
            objective_type=objective_type,
            quest_type=quest_type,
            target_area=target_area,
            target_mob=target_mob,
            target_item=target_item,
            target_npc=target_npc,
            target_room=target_room,
            target_count=target_count,
            target_phrase=target_phrase,
            riddle_question=riddle_question,
            return_npc=return_npc,
            requires_turn_in=requires_turn_in,
            status=status,
        )
        return ParsedQuest(
            name=body,
            raw_line=clean,
            status=status,
            objective_type=objective_type,
            quest_type=quest_type,
            target_mob=target_mob,
            target_item=target_item,
            target_area=target_area,
            target_npc=target_npc,
            target_room=target_room,
            target_count=target_count,
            target_phrase=target_phrase,
            pattern_id=pattern_id,
            rewards_text=rewards_text,
            min_level=min_level,
            needs_review=needs_review,
            requirements=requirements,
            steps=steps,
        )

    def parse_quests_output(self, lines: list[str]) -> list[ParsedQuest]:
        st = self.db.get_character_state()
        parsed_list: list[ParsedQuest] = []
        section_status = "pending"
        in_quest_table = False
        last_quest: Optional[ParsedQuest] = None

        for raw in lines:
            clean = strip_ansi(raw).strip()
            if not clean or DECORATIVE_LINE_RE.match(clean):
                continue
            low = clean.lower()

            if QUEST_TABLE_HEADER_RE.match(clean):
                in_quest_table = True
                last_quest = None
                continue

            if QUEST_HEADER_RE.match(clean):
                in_quest_table = False
                if "completed" in low:
                    section_status = "completed"
                elif "active" in low or "current" in low:
                    section_status = "pending"
                last_quest = None
                continue

            if "no active quests" in low or "you are not on any quests" in low:
                in_quest_table = False
                last_quest = None
                continue

            # Check if line is a continuation/reward line for the previous quest
            m_rew_only = REWARD_RE.match(clean)
            if m_rew_only and last_quest is not None:
                last_quest.rewards_text = m_rew_only.group(1).strip()
                last_quest.requirements["rewards_text"] = last_quest.rewards_text
                self.db.upsert_quest_record(
                    last_quest.name,
                    f"{last_quest.raw_line} | {clean}",
                    status=last_quest.status,
                    objective_type=last_quest.objective_type,
                    target_mob=last_quest.target_mob,
                    target_item=last_quest.target_item,
                    target_area=last_quest.target_area,
                    requirements=last_quest.requirements,
                    steps=last_quest.steps,
                    rewards_text=last_quest.rewards_text,
                    min_level=last_quest.min_level,
                )
                continue

            m_num = NUMBERED_PREFIX_RE.match(clean)
            candidate = m_num.group(1).strip() if m_num else clean
            pq = self.parse_quest_entry(
                candidate, default_status=section_status, in_table=in_quest_table
            )
            if pq is not None:
                # Preserve non-completed existing status if already in progress
                existing = self.db.get_quest(pq.name)
                if existing and existing.get("status") == "completed":
                    pq.status = "completed"
                elif existing and existing.get("status") == "in_progress" and pq.status == "pending":
                    pq.status = "in_progress"
                self.db.upsert_quest_record(
                    pq.name,
                    clean,
                    status=pq.status,
                    objective_type=pq.objective_type,
                    target_mob=pq.target_mob,
                    target_item=pq.target_item,
                    target_area=pq.target_area,
                    requirements=pq.requirements,
                    steps=pq.steps,
                    rewards_text=pq.rewards_text,
                    min_level=pq.min_level,
                    quest_type=pq.quest_type,
                    needs_review=pq.needs_review,
                    review_reason="unclassified_quest_pattern" if pq.needs_review else None,
                )
                parsed_list.append(pq)
                last_quest = pq
                continue

            # Unrecognized non-empty quest line -> log to unknown_lines
            self.db.log_unknown_line(
                raw_ansi=raw,
                plain_text=clean,
                context_mode="quests",
                room_vnum=st.get("room_vnum"),
                in_combat=bool(st.get("in_combat")),
            )

        return parsed_list

    # ------------------------------------------------------------------
    # 3. Target Lookup, Hidden Discoveries, Eligibility & Path Planning
    # ------------------------------------------------------------------
    @staticmethod
    def _quest_requirements(quest: dict[str, Any]) -> dict[str, Any]:
        try:
            data = json.loads(quest.get("requirements_json") or "{}")
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def get_quests_needing_review(self) -> list[dict[str, Any]]:
        return self.db.get_quests_needing_review()

    def resolve_quest_targets(self, quest: dict[str, Any]) -> dict[str, Any]:
        req = self._quest_requirements(quest)
        target_mob = quest.get("target_mob") or req.get("target_mob")
        target_area = quest.get("target_area") or req.get("target_area")
        target_item = quest.get("target_item") or req.get("target_item")
        target_npc = req.get("target_npc")
        target_room = req.get("target_room")

        area_row: Optional[dict[str, Any]] = None
        if target_area:
            row = self.db.conn.execute(
                "SELECT * FROM areas WHERE LOWER(name) LIKE ? ORDER BY LENGTH(name) ASC LIMIT 1",
                (f"%{target_area.lower()}%",),
            ).fetchone()
            if row:
                area_row = dict(row)

        mob_row: Optional[dict[str, Any]] = None
        spawn_rooms: list[dict[str, Any]] = []
        if target_mob:
            m_row = self.db.conn.execute(
                "SELECT * FROM mobs WHERE LOWER(name) LIKE ? LIMIT 1",
                (f"%{target_mob.lower()}%",),
            ).fetchone()
            if m_row:
                mob_row = dict(m_row)
            sp_rows = self.db.conn.execute(
                "SELECT * FROM mob_spawns WHERE LOWER(mob_name) LIKE ? ORDER BY seen_count DESC",
                (f"%{target_mob.lower()}%",),
            ).fetchall()
            spawn_rooms = [dict(r) for r in sp_rows]

        # Resolve NPC rooms via mob_spawns, quest_givers, or giver_room_key
        npc_rooms: list[dict[str, Any]] = []
        if target_npc:
            n_rows = self.db.conn.execute(
                "SELECT * FROM mob_spawns WHERE LOWER(mob_name) LIKE ? ORDER BY seen_count DESC",
                (f"%{target_npc.lower()}%",),
            ).fetchall()
            for r in n_rows:
                rm = self.db.get_room(r["room_key"])
                if rm and rm not in npc_rooms:
                    npc_rooms.append(rm)
            qg_rows = self.db.conn.execute(
                "SELECT * FROM quest_givers WHERE LOWER(mob_name) LIKE ?",
                (f"%{target_npc.lower()}%",),
            ).fetchall()
            for qg in qg_rows:
                rm = self.db.get_room(qg["room_key"])
                if rm and rm not in npc_rooms:
                    npc_rooms.append(rm)
        if quest.get("giver_room_key") and not npc_rooms:
            rm = self.db.get_room(quest["giver_room_key"])
            if rm:
                npc_rooms.append(rm)

        # Resolve named rooms + room_hint directly against rooms table
        target_rooms: list[dict[str, Any]] = []
        seen_target_keys: set[str] = set()
        room_queries: list[str] = []
        if target_room:
            room_queries.append(str(target_room))
        if quest.get("room_hint"):
            room_queries.append(str(quest["room_hint"]))
        elif req.get("room_hint"):
            room_queries.append(str(req["room_hint"]))
        for rq in room_queries:
            rm_rows = self.db.conn.execute(
                "SELECT * FROM rooms WHERE LOWER(title) LIKE ? OR LOWER(COALESCE(description, '')) LIKE ? ORDER BY vnum ASC",
                (f"%{rq.lower()}%", f"%{rq.lower()}%"),
            ).fetchall()
            for r in rm_rows:
                if r["room_key"] not in seen_target_keys:
                    seen_target_keys.add(r["room_key"])
                    target_rooms.append(dict(r))

        # Resolve items + mob_drops
        item_rows: list[dict[str, Any]] = []
        drop_mob_names: list[str] = []
        if target_item:
            item_rows = self.db.find_items_by_name_or_keyword(target_item)
            d_rows = self.db.conn.execute(
                "SELECT DISTINCT mob_name FROM mob_drops WHERE LOWER(item_name) LIKE ?",
                (f"%{target_item.lower()}%",),
            ).fetchall()
            drop_mob_names = [str(r["mob_name"]) for r in d_rows]
            for dmob in drop_mob_names:
                sp_rows = self.db.conn.execute(
                    "SELECT * FROM mob_spawns WHERE LOWER(mob_name) LIKE ? ORDER BY seen_count DESC",
                    (f"%{dmob.lower()}%",),
                ).fetchall()
                for r in sp_rows:
                    d = dict(r)
                    if d["room_key"] not in [sr["room_key"] for sr in spawn_rooms]:
                        spawn_rooms.append(d)

        area_rooms: list[dict[str, Any]] = []
        areas_to_check: list[str] = []
        if target_area:
            areas_to_check.append(str(target_area))
        for la in (req.get("linked_areas") or []):
            if la and str(la) not in areas_to_check:
                areas_to_check.append(str(la))
        seen_area_rkeys: set[str] = set()
        for a_name in areas_to_check:
            r_rows = self.db.conn.execute(
                "SELECT * FROM rooms WHERE LOWER(area) LIKE ? ORDER BY vnum ASC",
                (f"%{a_name.lower()}%",),
            ).fetchall()
            for r in r_rows:
                if r["room_key"] not in seen_area_rkeys:
                    seen_area_rkeys.add(r["room_key"])
                    area_rooms.append(dict(r))

        # Incorporate catalog entry links + requirements linked_rooms / linked_mobs
        cat_entry = self.db.get_quest_catalog_entry(quest.get("name") or "") or (
            self.db.get_quest_catalog_entry(str(req.get("catalog_keyword"))) if req.get("catalog_keyword") else None
        ) or (
            self.db.get_quest_catalog_entry(target_area) if target_area else None
        )
        catalog_rooms: list[dict[str, Any]] = []
        seen_cat_rkeys: set[str] = set()
        raw_linked_rooms = list(req.get("linked_rooms") or [])
        if cat_entry and cat_entry.get("linked_rooms_json"):
            try:
                raw_linked_rooms.extend(json.loads(cat_entry["linked_rooms_json"]))
            except Exception:
                pass
        for lr in raw_linked_rooms:
            if not isinstance(lr, dict):
                continue
            rk = lr.get("room_key")
            if rk and rk not in seen_cat_rkeys:
                rm = self.db.get_room(rk)
                if rm:
                    seen_cat_rkeys.add(rk)
                    catalog_rooms.append(rm)
        for lm in (req.get("linked_mobs") or []):
            if lm and (not target_mob or str(lm).lower() != str(target_mob).lower()):
                sp_rows = self.db.conn.execute(
                    "SELECT * FROM mob_spawns WHERE LOWER(mob_name) LIKE ? ORDER BY seen_count DESC",
                    (f"%{str(lm).lower()}%",),
                ).fetchall()
                for r in sp_rows:
                    d = dict(r)
                    if d["room_key"] not in [sr["room_key"] for sr in spawn_rooms]:
                        spawn_rooms.append(d)

        # Incorporate mapper's secret_discoveries and secret exits in relevant rooms
        candidate_keys = (
            [r["room_key"] for r in spawn_rooms]
            + [r["room_key"] for r in area_rooms]
            + [r["room_key"] for r in target_rooms]
            + [r["room_key"] for r in npc_rooms]
            + [r["room_key"] for r in catalog_rooms]
        )
        secret_discoveries: list[dict[str, Any]] = []
        secret_exits: list[dict[str, Any]] = []
        if candidate_keys:
            placeholders = ",".join("?" for _ in candidate_keys)
            sd_rows = self.db.conn.execute(
                f"SELECT * FROM secret_discoveries WHERE room_key IN ({placeholders})",
                tuple(candidate_keys),
            ).fetchall()
            secret_discoveries = [dict(r) for r in sd_rows]
            se_rows = self.db.conn.execute(
                f"SELECT * FROM room_exits WHERE (from_room_key IN ({placeholders}) OR to_room_key IN ({placeholders})) AND is_secret = 1",
                tuple(candidate_keys) + tuple(candidate_keys),
            ).fetchall()
            secret_exits = [dict(r) for r in se_rows]
        else:
            sd_rows = self.db.conn.execute("SELECT * FROM secret_discoveries").fetchall()
            secret_discoveries = [dict(r) for r in sd_rows]

        # Hidden items visible via rooms or secret discoveries
        hidden_item_rooms: list[dict[str, Any]] = []
        if target_item:
            low_item = target_item.lower()
            for r in area_rooms + target_rooms:
                if low_item in str(r.get("items_seen_json") or "").lower():
                    if r not in hidden_item_rooms:
                        hidden_item_rooms.append(r)
            for sd in secret_discoveries:
                if low_item in str(sd.get("result_plain") or "").lower():
                    rm = self.db.get_room(sd["room_key"])
                    if rm and rm not in hidden_item_rooms:
                        hidden_item_rooms.append(rm)

        return {
            "area": area_row,
            "mob": mob_row,
            "items": item_rows,
            "drop_mobs": drop_mob_names,
            "spawn_rooms": spawn_rooms,
            "npc_rooms": npc_rooms,
            "target_rooms": target_rooms,
            "area_rooms": area_rooms,
            "catalog_entry": cat_entry,
            "catalog_rooms": catalog_rooms,
            "secret_discoveries": secret_discoveries,
            "secret_exits": secret_exits,
            "hidden_item_rooms": hidden_item_rooms,
        }

    def evaluate_quest_safety(
        self,
        quest: dict[str, Any],
        player_state: Optional[dict[str, Any]] = None,
    ) -> tuple[bool, str, bool]:
        """Return (safe, reason, should_abandon_if_supported)."""
        st = player_state or self.db.get_character_state()
        if self.survival.corpse_time_remaining() is not None:
            return False, "corpse_recovery_active", False

        hp_cur = st.get("hp_cur")
        hp_max = st.get("hp_max")
        if hp_cur is not None and hp_max is not None and int(hp_max) > 0:
            if (int(hp_cur) / int(hp_max)) < 0.35:
                return False, "hp_too_low_risk_corpse", False

        if self.survival.needs_early_bp_refill():
            return False, "bp_low_risk_corpse", False

        ok_align, align_reason = self.survival.check_alignment_in_range()
        if not ok_align:
            return False, f"alignment_out_of_range:{align_reason}", True

        resolved = self.resolve_quest_targets(quest)
        lvl = st.get("level")
        area = resolved["area"]
        min_lvl = quest.get("min_level") or (area.get("rec_min_level") if area else None)
        if lvl is not None and min_lvl is not None and int(min_lvl) > int(lvl) + 3:
            return False, f"area_level_too_high:{min_lvl}>{lvl}", True

        # Check mob estimated level or dangerous consider output
        mob = resolved["mob"]
        if mob:
            est = mob.get("estimated_level")
            if lvl is not None and est is not None and int(est) > int(lvl) + 4:
                return False, f"mob_level_too_high:{est}>{lvl}", True
            ctext = str(mob.get("consider_text") or "").lower()
            if any(bad in ctext for bad in ("suicide", "death wish", "mad!", "you would die")):
                return False, "mob_consider_deadly", True

        # Check dangerous rooms for resolved destination
        dest_rooms = (
            [self.db.get_room(r["room_key"]) for r in resolved["spawn_rooms"]]
            + resolved["target_rooms"]
            + resolved["npc_rooms"]
            + resolved["hidden_item_rooms"]
        )
        dest_rooms = [r for r in dest_rooms if r is not None]
        if dest_rooms and all(int(r.get("dangerous") or 0) == 1 for r in dest_rooms):
            return False, "target_in_dangerous_room", True
        if not dest_rooms and resolved["area_rooms"] and all(int(r.get("dangerous") or 0) == 1 for r in resolved["area_rooms"]):
            return False, "area_rooms_all_dangerous", True

        # Check area-level alignment rules if recorded in alignment_rules
        target_area = quest.get("target_area") or (area["name"] if area else None)
        align_val = st.get("alignment")
        if target_area and align_val is not None:
            arule = self.db.conn.execute(
                "SELECT * FROM alignment_rules WHERE scope_type = 'area' AND LOWER(scope_name) = LOWER(?)",
                (target_area,),
            ).fetchone()
            if arule:
                mn = int(arule["min_align"]) if arule["min_align"] is not None else -1000
                mx = int(arule["max_align"]) if arule["max_align"] is not None else 1000
                if int(align_val) < mn or int(align_val) > mx:
                    return False, f"alignment_forbidden_area:{target_area}", True

        # Respect alignment rules vs target mob alignment if known
        cls = (st.get("class_name") or "").lower()
        if mob and mob.get("mob_alignment"):
            ma = str(mob["mob_alignment"]).lower()
            if cls in ("paladin", "angel") and ma == "good":
                return False, "mob_alignment_conflict_good", True
            if cls in ("demon", "vampire") and ma == "evil":
                if align_val is not None and int(align_val) >= -350:
                    return False, "mob_alignment_conflict_evil", True

        # Check verified discovery_facts for target mob / target area danger
        if self.world_intel is not None and hasattr(self.world_intel, "get_verified_discovery_fact"):
            target_mob_name = quest.get("target_mob") or (mob.get("name") if mob else None)
            checks: list[tuple[str, Optional[str]]] = [
                ("mob", str(target_mob_name) if target_mob_name else None),
                ("area", str(target_area) if target_area else None),
            ]
            for etype, ename in checks:
                if not ename:
                    continue
                for df_field in ("dangerous", "avoid"):
                    try:
                        df = self.world_intel.get_verified_discovery_fact(etype, ename, df_field)
                        if (
                            df
                            and df.get("status") in ("validated", "context-dependent")
                            and df.get("provenance") != "player_supplied"
                        ):
                            if bool(json.loads(df.get("fact_value_json") or "false")):
                                return False, f"discovery_verified_unsafe:{etype}:{ename}", True
                    except Exception:
                        pass

        return True, "safe", False

    async def maybe_abandon_unsafe_quest(self, quest_name: str, reason: str) -> dict[str, Any]:
        """Abandon/refuse in game ONLY if `help quests` confirms an abandon/refuse command."""
        await self.ensure_quest_help_read()
        rules = self._quest_help_rules or self.parse_help_quests_rules(self.db.get_help_topic_body("quests"))
        cmd = rules.get("abandon_command")
        if cmd and (rules.get("supports_abandon") or rules.get("supports_refuse")):
            cd_key = self._cmd_key(quest_name, cmd)
            if not self.gate.is_on_cooldown(cd_key):
                try:
                    res = await self.gate.send(cmd, cooldown_key=cd_key)
                    if res.outcome == "ok":
                        self.db.update_quest_status(quest_name, "abandoned", last_error=f"abandoned:{reason}")
                        return {"abandoned": True, "command": cmd, "reason": reason}
                except FailedActionError:
                    pass
        self.db.update_quest_status(quest_name, "blocked", last_error=f"skipped_unsafe:{reason}")
        return {"abandoned": False, "command": None, "reason": reason, "skipped_locally": True}

    def is_quest_eligible(self, quest: dict[str, Any], player_state: Optional[dict[str, Any]] = None) -> tuple[bool, str]:
        st = player_state or self.db.get_character_state()
        status = str(quest.get("status") or "pending").lower()
        if status in ("completed", "blocked", "abandoned", "needs_review") or int(quest.get("needs_review") or 0) == 1:
            return False, f"quest_status_{status}"

        safe, reason, _ = self.evaluate_quest_safety(quest, st)
        if not safe:
            return False, reason

        # Skip quest if every candidate primary command is currently on cooldown or exceeded 3 failures
        if self._is_quest_on_cooldown_or_exhausted(quest):
            return False, "quest_command_cooldown"

        return True, "eligible"

    def _cmd_key(self, quest_name: str, cmd: str) -> str:
        return f"quest:{quest_name.lower()}:{cmd.lower()}"

    def _can_try_command(self, quest_name: str, cmd: str) -> bool:
        ckey = self._cmd_key(quest_name, cmd)
        if self.gate.is_on_cooldown(ckey):
            return False
        if self._cmd_fail_counts.get(ckey, 0) >= MAX_QUEST_CMD_RETRIES:
            return False
        return True

    def _record_cmd_failure(self, quest_name: str, cmd: str, reason: str) -> int:
        ckey = self._cmd_key(quest_name, cmd)
        count = self._cmd_fail_counts.get(ckey, 0) + 1
        self._cmd_fail_counts[ckey] = count
        self._save_fail_counts()
        q = self.db.get_quest(quest_name)
        total_fails = (int(q["fail_count"]) if q else 0) + 1
        self.db.update_quest_status(
            quest_name,
            q["status"] if q else "in_progress",
            fail_count=total_fails,
            last_error=f"{cmd}: {reason}",
        )
        # Put on CommandGate cooldown once it hits failure or max retries; after 3 failures mark needs_review
        if not self.gate.is_on_cooldown(ckey):
            self.gate._apply_failure_cooldown(ckey, self.gate._clock())
        if count >= MAX_QUEST_CMD_RETRIES:
            self.db.mark_quest_needs_review(quest_name, f"max_step_retries:{cmd}:{reason}")
        return count

    def _is_quest_on_cooldown_or_exhausted(self, quest: dict[str, Any]) -> bool:
        qname = quest["name"]
        req = self._quest_requirements(quest)
        prefix = f"quest:{qname.lower()}:"
        target_mob = quest.get("target_mob") or req.get("target_mob")
        target_item = quest.get("target_item") or req.get("target_item")
        target_npc = req.get("target_npc")
        target_phrase = req.get("target_phrase")
        qtype = quest.get("quest_type") or req.get("quest_type") or "other"

        candidate_cmds: list[str] = []
        if target_item and target_npc and qtype == "deliver_item":
            candidate_cmds.append(
                f"give {target_item.split()[-1].lower()} {target_npc.split()[-1].lower()}"
            )
        if target_phrase and qtype == "speak_phrase":
            candidate_cmds.append(f"say {target_phrase.lower()}")
        if target_item:
            candidate_cmds.append(f"get {target_item.split()[-1].lower()}")
        if target_mob:
            candidate_cmds.append(f"kill {_mob_kw(target_mob)}")

        if candidate_cmds and all(not self._can_try_command(qname, c) for c in candidate_cmds):
            resolved = self.resolve_quest_targets(quest)
            has_untried_hidden = any(
                self._can_try_command(qname, sd["command_used"])
                for sd in resolved["secret_discoveries"]
            )
            if not has_untried_hidden:
                return True
        for k, cnt in self._cmd_fail_counts.items():
            if k.startswith(prefix) and cnt >= MAX_QUEST_CMD_RETRIES and not candidate_cmds:
                return True
        return False

    def choose_best_catalog_quest(
        self,
        player_state: Optional[dict[str, Any]] = None,
        *,
        gear_upgrades_wanted: Optional[bool] = None,
    ) -> Optional[dict[str, Any]]:
        return self.catalog.choose_catalog_quest(
            player_state,
            gear_upgrades_wanted=gear_upgrades_wanted,
        )

    async def solve_riddle(
        self,
        riddle_text: str,
        *,
        source: Optional[str] = None,
        command_template: str = "say {answer}",
        area: Optional[str] = None,
        room_key: Optional[str] = None,
    ) -> dict[str, Any]:
        return await self.riddles.solve_riddle(
            riddle_text,
            source=source,
            command_template=command_template,
            area=area,
            room_key=room_key,
        )

    def get_next_eligible_quest(self, player_state: Optional[dict[str, Any]] = None) -> Optional[dict[str, Any]]:
        st = player_state or self.db.get_character_state()
        quests = self.db.get_quests()

        catalog_scores: dict[str, float] = {}
        for cq in self.db.get_quest_catalog():
            ok, sc, _ = self.catalog.score_catalog_quest(cq, st)
            if ok:
                catalog_scores[cq["title"].lower()] = sc
                catalog_scores[cq["keyword"].lower()] = sc
            else:
                if not int(cq.get("puzzle_solvable", 1)):
                    catalog_scores[cq["title"].lower()] = -9999.0
                    catalog_scores[cq["keyword"].lower()] = -9999.0

        def _sort_key(q: dict[str, Any]) -> tuple[int, float, int, str]:
            in_prog = 0 if q.get("status") == "in_progress" else 1
            qlow = q["name"].lower()
            area_low = str(q.get("target_area") or "").lower()
            cat_sc = catalog_scores.get(qlow, catalog_scores.get(area_low, 0.0))
            return (in_prog, -cat_sc, q.get("fail_count", 0), q["name"])

        ordered = sorted(quests, key=_sort_key)
        for q in ordered:
            cat_entry = self.db.get_quest_catalog_entry(q["name"])
            if cat_entry and not int(cat_entry.get("puzzle_solvable", 1)):
                continue
            ok, _ = self.is_quest_eligible(q, st)
            if ok:
                return q
        return None

    async def _send_quest_command(
        self,
        quest_name: str,
        cmd: str,
    ) -> tuple[bool, list[str], str]:
        if not self._can_try_command(quest_name, cmd):
            return False, [], "command_cooldown_or_max_retries"
        ckey = self._cmd_key(quest_name, cmd)
        try:
            res = await self.gate.send(cmd, cooldown_key=ckey)
        except FailedActionError as exc:
            self._record_cmd_failure(quest_name, cmd, str(exc))
            return False, [], str(exc)

        if res.outcome != "ok":
            self._record_cmd_failure(quest_name, cmd, res.failure_reason or res.outcome)
            return False, res.lines, res.failure_reason or res.outcome
        return True, res.lines, "ok"

    @staticmethod
    def _is_authoritative_completion_text(text: str) -> bool:
        clean = str(text or "")
        if not clean or AUTHORITATIVE_NOT_COMPLETE_RE.search(clean):
            return False
        return bool(
            QUEST_COMPLETE_RE.search(clean)
            or QUESTMASTER_COMPLETE_CONFIRM_RE.search(clean)
        )

    @staticmethod
    def _extract_numeric_rewards(text: Optional[str]) -> dict[str, int]:
        out = {"xp": 0, "glory": 0, "qp": 0, "gold": 0}
        if not text:
            return out
        s = str(text)
        m_xp = re.search(r"(\d+)\s*(?:xp|exp|experience(?:\s+points?)?)\b", s, re.IGNORECASE)
        if m_xp:
            out["xp"] = int(m_xp.group(1))
        m_gl = re.search(r"(\d+)\s*(?:glory(?:\s+points?)?)\b", s, re.IGNORECASE)
        if m_gl:
            out["glory"] = int(m_gl.group(1))
        m_qp = re.search(r"(\d+)\s*(?:qp|quest\s+points?)\b", s, re.IGNORECASE)
        if m_qp:
            out["qp"] = int(m_qp.group(1))
        m_gold = re.search(r"(\d+)\s*(?:gold(?:\s+coins?)?|coins?)\b", s, re.IGNORECASE)
        if m_gold:
            out["gold"] = int(m_gold.group(1))
        return out

    def _complete_quest(
        self,
        quest: dict[str, Any],
        *,
        rewards_text: Optional[str],
        xp_gained: Optional[int] = None,
        glory_gained: Optional[int] = None,
        qp_gained: Optional[int] = None,
        gold_gained: Optional[int] = None,
        provenance: str = "direct_completion",
    ) -> dict[str, Any]:
        qname = quest["name"]
        fresh = self.db.get_quest(qname) or quest
        already_completed = str(fresh.get("status") or "").lower() == "completed"
        parsed_nums = self._extract_numeric_rewards(rewards_text)
        eff_xp = int(xp_gained if xp_gained is not None else parsed_nums["xp"])
        eff_glory = int(glory_gained if glory_gained is not None else parsed_nums["glory"])
        eff_qp = int(qp_gained if qp_gained is not None else parsed_nums["qp"])
        eff_gold = int(gold_gained if gold_gained is not None else parsed_nums["gold"])

        if already_completed:
            # Strict idempotency: never duplicate logs, XP/glory credits, or pattern increments.
            updates: dict[str, Any] = {}
            if rewards_text and not fresh.get("rewards_text"):
                updates["rewards_text"] = rewards_text
            if eff_xp > 0 and int(fresh.get("xp_gained") or 0) == 0:
                updates["xp_gained"] = eff_xp
            if eff_qp > 0 and int(fresh.get("qp_gained") or 0) == 0:
                updates["qp_gained"] = eff_qp
            if eff_gold > 0 and int(fresh.get("gold_gained") or 0) == 0:
                updates["gold_gained"] = eff_gold
            if updates:
                cols = ", ".join(f"{k} = ?" for k in updates)
                self.db.conn.execute(
                    f"UPDATE quests SET {cols} WHERE LOWER(name) = LOWER(?)",
                    [*updates.values(), qname],
                )
                self.db.conn.commit()
            return {"completed": True, "already_completed": True, "quest": qname}

        req = self._quest_requirements(fresh)
        qtype = fresh.get("quest_type") or req.get("quest_type") or "other"
        target_count = int(req.get("target_count") or 1)
        req["progress_count"] = target_count
        req["completion_provenance"] = provenance
        if eff_glory > 0:
            req["glory_gained"] = eff_glory
        existing_steps = self._load_quest_steps(fresh)
        done_steps = (
            [{**s, "done": True} for s in existing_steps]
            if existing_steps
            else self._build_steps_for_quest(
                objective_type=fresh.get("objective_type") or "general",
                quest_type=qtype,
                target_area=fresh.get("target_area"),
                target_mob=fresh.get("target_mob"),
                target_item=fresh.get("target_item"),
                target_npc=req.get("target_npc"),
                target_room=req.get("target_room"),
                target_count=target_count,
                target_phrase=req.get("target_phrase"),
                riddle_question=req.get("riddle_question"),
                return_npc=req.get("return_npc"),
                requires_turn_in=bool(req.get("requires_turn_in")),
                status="completed",
            )
        )
        self.db.update_quest_status(
            qname,
            "completed",
            rewards_text=rewards_text,
            steps=done_steps,
            requirements=req,
            needs_review=False,
            current_step_index=len(done_steps),
            quest_stage="quest_completed",
        )
        if eff_glory > 0:
            st_cur = self.db.get_character_state()
            self.db.update_character_vitals(
                glory=int(st_cur.get("glory") or 0) + eff_glory
            )
        pid = req.get("pattern_id") or req.get("proposed_pattern_id")
        raw_sample = (fresh.get("raw_assignment_text") or fresh.get("raw_line") or "").strip()
        if not pid and raw_sample:
            s_row = self.db.conn.execute(
                "SELECT matched_pattern_id, proposed_pattern_id FROM quest_samples WHERE text = ?",
                (raw_sample,),
            ).fetchone()
            if s_row:
                pid = s_row["matched_pattern_id"] or s_row["proposed_pattern_id"]
        if pid:
            self.db.increment_quest_pattern_solved(int(pid))
        if raw_sample:
            self.db.update_quest_sample_outcome(
                raw_sample,
                "completed",
                matched_pattern_id=int(pid) if pid else None,
                needs_review=False,
            )
        self._log_quest_reward_items(rewards_text)
        self._record_quest_completion(
            fresh,
            rewards_text,
            xp_gained=eff_xp if eff_xp > 0 else None,
            qp_gained=eff_qp if eff_qp > 0 else None,
            gold_gained=eff_gold if eff_gold > 0 else None,
        )
        hub = getattr(self, "integration", None)
        if hub is not None and hasattr(hub, "emit"):
            hub.emit(
                "quest_updated",
                {
                    "quest_name": qname,
                    "status": "completed",
                    "quest_stage": "quest_completed",
                    "completed": True,
                    "rewards": rewards_text,
                    "xp_gained": eff_xp,
                    "glory_gained": eff_glory,
                    "qp_gained": eff_qp,
                    "gold_gained": eff_gold,
                    "provenance": provenance,
                },
                source="quests",
            )
        return {"completed": True, "already_completed": False, "quest": qname}

    def observe_public_quest_announcement(
        self,
        *,
        raw_line: str,
        parsed: Optional[dict[str, Any]] = None,
        clock_ts: Optional[float] = None,
    ) -> dict[str, Any]:
        """Persist and reconcile an unsolicited public quest-completion broadcast."""
        import hashlib as _hashlib

        clean_line = strip_ansi(str(raw_line or "")).strip()
        info = dict(parsed) if parsed is not None else (parse_quest_announcement_line(clean_line) or {})
        if not info or not info.get("player_name"):
            return {"observed": False, "matched": False, "completed": False, "reason": "unrecognized_announcement"}

        now_ts = float(clock_ts if clock_ts is not None else self._now_utc())
        ts_bucket = int(now_ts // 5.0)
        norm_clean = re.sub(r"\s+", " ", clean_line).lower()
        norm_key_src = f"{norm_clean}::{ts_bucket}"
        dedupe_key = _hashlib.sha256(norm_key_src.encode("utf-8", errors="replace")).hexdigest()

        ann_player = str(info.get("player_name") or "").strip()
        quest_title = str(info.get("quest_title") or "").strip() or None
        rewards_text = str(info.get("rewards_text") or "").strip() or None
        xp_gained = int(info.get("xp_gained") or 0)
        glory_gained = int(info.get("glory_gained") or 0)
        qp_gained = int(info.get("qp_gained") or 0)
        gold_gained = int(info.get("gold_gained") or 0)
        provenance = str(info.get("provenance") or "public_quest_announcement_unverified_format")

        st = self.db.get_character_state()
        local_char = str(st.get("char_name") or "").strip()

        if not local_char or local_char.lower() == "examplechar":
            rec = self.db.record_quest_announcement(
                dedupe_key=dedupe_key,
                raw_line=clean_line,
                character_name=local_char or None,
                player_name=ann_player,
                quest_title=quest_title,
                rewards_text=rewards_text,
                xp_gained=xp_gained,
                glory_gained=glory_gained,
                qp_gained=qp_gained,
                gold_gained=gold_gained,
                provenance=provenance,
                ambiguity_status="unknown_local_character",
                linked=False,
                clock_ts=now_ts,
            )
            return {
                "observed": True,
                "matched": False,
                "completed": False,
                "reason": "unknown_local_character",
                "announcement_id": rec.get("id"),
            }

        if ann_player.lower() != local_char.lower():
            rec = self.db.record_quest_announcement(
                dedupe_key=dedupe_key,
                raw_line=clean_line,
                character_name=local_char,
                player_name=ann_player,
                quest_title=quest_title,
                rewards_text=rewards_text,
                xp_gained=xp_gained,
                glory_gained=glory_gained,
                qp_gained=qp_gained,
                gold_gained=gold_gained,
                provenance=provenance,
                ambiguity_status="other_player",
                linked=False,
                clock_ts=now_ts,
            )
            return {
                "observed": True,
                "matched": False,
                "completed": False,
                "reason": "other_player_announcement",
                "player_name": ann_player,
                "announcement_id": rec.get("id"),
            }

        matched_quest: Optional[dict[str, Any]] = None
        ambiguity_status = "unresolved"
        all_quests = self.db.get_quests()
        active_quests = self.db.get_active_quests()

        if quest_title:
            qt_low = quest_title.lower()
            exact_active = [q for q in active_quests if str(q.get("name") or "").strip().lower() == qt_low]
            exact_all = [q for q in all_quests if str(q.get("name") or "").strip().lower() == qt_low]
            if len(exact_active) == 1:
                matched_quest = exact_active[0]
                ambiguity_status = "matched_exact_title"
            elif len(exact_all) == 1:
                matched_quest = exact_all[0]
                ambiguity_status = "matched_exact_title_already_completed" if str(matched_quest.get("status") or "").lower() == "completed" else "matched_exact_title"
            else:
                partial_active = [
                    q
                    for q in active_quests
                    if qt_low in str(q.get("name") or "").lower() or str(q.get("name") or "").lower() in qt_low
                ]
                if len(partial_active) == 1:
                    matched_quest = partial_active[0]
                    ambiguity_status = "matched_partial_title"
                elif len(partial_active) > 1:
                    ambiguity_status = "ambiguous_title_match"
                else:
                    partial_all = [
                        q
                        for q in all_quests
                        if qt_low in str(q.get("name") or "").lower() or str(q.get("name") or "").lower() in qt_low
                    ]
                    if len(partial_all) == 1:
                        matched_quest = partial_all[0]
                        ambiguity_status = "matched_partial_title"
                    elif len(partial_all) > 1:
                        ambiguity_status = "ambiguous_title_match"
                    else:
                        ambiguity_status = "quest_title_not_in_db"
        else:
            # Untitled broadcast: associate ONLY when unambiguously 1 active quest exists.
            if len(active_quests) == 1:
                matched_quest = active_quests[0]
                ambiguity_status = "unambiguous_single_active_quest"
            elif len(active_quests) > 1:
                ambiguity_status = "ambiguous_multiple_active_quests"
            else:
                ambiguity_status = "no_active_quest"

        if matched_quest is None:
            rec = self.db.record_quest_announcement(
                dedupe_key=dedupe_key,
                raw_line=clean_line,
                character_name=local_char,
                player_name=ann_player,
                quest_title=quest_title,
                matched_quest_name=None,
                rewards_text=rewards_text,
                xp_gained=xp_gained,
                glory_gained=glory_gained,
                qp_gained=qp_gained,
                gold_gained=gold_gained,
                provenance=provenance,
                ambiguity_status=ambiguity_status,
                linked=False,
                clock_ts=now_ts,
            )
            return {
                "observed": True,
                "matched": False,
                "completed": False,
                "reason": ambiguity_status,
                "candidate_count": len(active_quests),
                "announcement_id": rec.get("id"),
            }

        rec = self.db.record_quest_announcement(
            dedupe_key=dedupe_key,
            raw_line=clean_line,
            character_name=local_char,
            player_name=ann_player,
            quest_title=quest_title,
            matched_quest_name=matched_quest["name"],
            rewards_text=rewards_text,
            xp_gained=xp_gained,
            glory_gained=glory_gained,
            qp_gained=qp_gained,
            gold_gained=gold_gained,
            provenance=provenance,
            ambiguity_status=ambiguity_status,
            linked=True,
            clock_ts=now_ts,
        )
        eff_rew = rewards_text or matched_quest.get("rewards_text") or "public_quest_announcement"
        comp_res = self._complete_quest(
            matched_quest,
            rewards_text=eff_rew,
            xp_gained=xp_gained if xp_gained > 0 else None,
            glory_gained=glory_gained if glory_gained > 0 else None,
            qp_gained=qp_gained if qp_gained > 0 else None,
            gold_gained=gold_gained if gold_gained > 0 else None,
            provenance="public_quest_announcement",
        )
        return {
            "observed": True,
            "matched": True,
            "completed": True,
            "already_completed": bool(comp_res.get("already_completed")),
            "quest": matched_quest["name"],
            "ambiguity_status": ambiguity_status,
            "announcement_id": rec.get("id"),
            "inserted": bool(rec.get("inserted")),
            "xp_gained": xp_gained,
            "glory_gained": glory_gained,
            "qp_gained": qp_gained,
            "gold_gained": gold_gained,
        }

    def on_mob_killed(self, mob_name: str) -> list[str]:
        """Update active kill_mob / kill_n_mobs quests when a matching mob is slain."""
        clean_m = str(mob_name or "").strip().lower()
        if not clean_m:
            return []
        updated: list[str] = []
        for q in self.db.get_quests():
            status = str(q.get("status") or "").lower()
            if status in ("completed", "abandoned", "needs_review"):
                continue
            tmob = str(q.get("target_mob") or "").strip().lower()
            if not tmob or (tmob != clean_m and tmob not in clean_m and clean_m not in tmob):
                continue
            req = self._quest_requirements(q)
            qtype = str(q.get("quest_type") or req.get("quest_type") or "").lower()
            if qtype not in ("kill_mob", "kill_n_mobs", "hunt", ""):
                continue
            prog = int(req.get("progress_count") or 0) + 1
            tcount = max(1, int(req.get("target_count") or 1))
            req["progress_count"] = prog
            req["target_count"] = tcount
            steps = self._load_quest_steps(q)
            stage_val = "objective_completed" if prog >= tcount else (q.get("quest_stage") or "in_progress")
            self.db.update_quest_status(q["name"], "in_progress", requirements=req, quest_stage=stage_val)
            updated.append(str(q["name"]))
            hub = getattr(self, "integration", None)
            if hub is not None and hasattr(hub, "emit"):
                hub.emit(
                    "quest_updated",
                    {
                        "quest_name": q["name"],
                        "status": "in_progress",
                        "quest_stage": stage_val,
                        "completed": False,
                        "progress": prog,
                        "target_count": tcount,
                        "mob_name": mob_name,
                        "ready_for_turn_in": prog >= tcount and self._has_pending_turn_in(steps),
                    },
                    source="quests",
                )
        return updated

    def on_room_entered(self, room_key: str, *, area: Optional[str] = None) -> list[str]:
        """Mark visit_location quest progress when entering a matching target room/area."""
        rk_low = str(room_key or "").strip().lower()
        area_low = str(area or "").strip().lower()
        if not rk_low:
            return []
        updated: list[str] = []
        for q in self.db.get_quests():
            status = str(q.get("status") or "").lower()
            if status in ("completed", "abandoned", "needs_review"):
                continue
            req = self._quest_requirements(q)
            qtype = str(q.get("quest_type") or req.get("quest_type") or "").lower()
            if qtype != "visit_location":
                continue
            t_room = str(req.get("target_room") or "").strip().lower()
            t_area = str(q.get("target_area") or "").strip().lower()
            matched = (t_room and t_room in rk_low) or (t_area and area_low and t_area == area_low)
            if not matched:
                continue
            req["progress_count"] = max(1, int(req.get("target_count") or 1))
            self.db.update_quest_status(q["name"], "in_progress", requirements=req)
            updated.append(str(q["name"]))
            hub = getattr(self, "integration", None)
            if hub is not None and hasattr(hub, "emit"):
                hub.emit(
                    "quest_updated",
                    {"quest_name": q["name"], "status": "in_progress", "room_key": room_key},
                    source="quests",
                )
        return updated

    @staticmethod
    def _extract_item_reward_names(rewards_text: Optional[str]) -> list[str]:
        if not rewards_text:
            return []
        skip_synthetic = {
            "quest_target_slain",
            "location_visited",
            "phrase_spoken",
            "item_delivered",
            "items_collected",
        }
        items: list[str] = []
        parts = re.split(r",|\band\b", rewards_text)
        for raw in parts:
            cand = raw.strip().strip(".'\"")
            if not cand or cand.lower() in skip_synthetic:
                continue
            if re.match(
                r"^\d+\s*(?:xp|exp|qp|gold|coins?|silver|copper|pracs?|practices?|quest\s+points?|experience)\b",
                cand,
                re.IGNORECASE,
            ):
                continue
            if re.fullmatch(r"\d+", cand):
                continue
            if len(cand) >= 3:
                items.append(cand)
        return items

    def _log_quest_reward_items(self, rewards_text: Optional[str]) -> list[str]:
        st = self.db.get_character_state()
        r_key = st.get("room_key")
        logged: list[str] = []
        for item_name in self._extract_item_reward_names(rewards_text):
            if self.catalogue is not None and hasattr(self.catalogue, "log_item_encounter"):
                self.catalogue.log_item_encounter(
                    item_name,
                    source="quest_reward",
                    origin_room_key=r_key,
                    enqueue_identify=True,
                )
            else:
                key = self.db.upsert_item(
                    name=item_name,
                    keywords=item_name.lower(),
                    source="quest_reward",
                    origin_room_key=r_key,
                    seen_char_class=st.get("class_name"),
                    seen_char_level=st.get("level"),
                    increment_seen=True,
                )
                self.db.enqueue_identify_item(
                    key,
                    item_name,
                    item_name.split()[-1].lower(),
                    source="quest_reward",
                )
            logged.append(item_name)
        return logged

    @staticmethod
    def _extract_reward_from_text(joined_text: str, fallback: Optional[str] = None) -> Optional[str]:
        m_rew = REWARD_RE.search(joined_text)
        if m_rew:
            return m_rew.group(1).strip().strip(".'\"")
        m_for = FOR_REWARD_RE.search(joined_text)
        if m_for:
            return m_for.group(1).strip().strip(".'\"")
        m_comp = QUEST_COMPLETE_RE.search(joined_text)
        if m_comp and m_comp.lastindex and m_comp.group(1):
            return m_comp.group(1).strip().strip(".'\"")
        return fallback

    def _load_quest_steps(self, quest: dict[str, Any]) -> list[dict[str, Any]]:
        try:
            raw = json.loads(quest.get("steps_json") or "[]")
            if isinstance(raw, list) and raw:
                return [dict(s) for s in raw if isinstance(s, dict)]
        except Exception:
            pass
        req = self._quest_requirements(quest)
        return self._build_steps_for_quest(
            objective_type=quest.get("objective_type") or "general",
            quest_type=quest.get("quest_type") or req.get("quest_type") or "other",
            target_area=quest.get("target_area") or req.get("target_area"),
            target_mob=quest.get("target_mob") or req.get("target_mob"),
            target_item=quest.get("target_item") or req.get("target_item"),
            target_npc=req.get("target_npc"),
            target_room=req.get("target_room"),
            target_count=int(req.get("target_count") or 1),
            target_phrase=req.get("target_phrase"),
            riddle_question=req.get("riddle_question"),
            return_npc=req.get("return_npc"),
            requires_turn_in=bool(req.get("requires_turn_in")),
            status=str(quest.get("status") or "pending"),
        )

    @staticmethod
    def _first_pending_step_index(steps: list[dict[str, Any]], cur_idx: int = 0) -> int:
        idx = max(0, int(cur_idx))
        while idx < len(steps) and steps[idx].get("done"):
            idx += 1
        return idx

    def _save_step_progress(
        self,
        quest_name: str,
        steps: list[dict[str, Any]],
        current_step_index: int,
        *,
        status: str = "in_progress",
        requirements: Optional[dict[str, Any]] = None,
        quest_stage: Optional[str] = None,
    ) -> None:
        self.db.update_quest_status(
            quest_name,
            status,
            steps=steps,
            requirements=requirements,
            current_step_index=max(0, min(int(current_step_index), len(steps))),
            quest_stage=quest_stage,
        )

    @staticmethod
    def _has_pending_turn_in(steps: list[dict[str, Any]]) -> bool:
        return any(s.get("step") == "turn_in" and not s.get("done") for s in steps)

    def _mark_steps_done_before_turn_in(
        self,
        quest_name: str,
        steps: list[dict[str, Any]],
        *,
        requirements: Optional[dict[str, Any]] = None,
        quest_stage: Optional[str] = "objective_completed",
    ) -> int:
        turn_in_idx = len(steps)
        for idx, s in enumerate(steps):
            if s.get("step") == "turn_in":
                turn_in_idx = idx
                break
            s["done"] = True
        self._save_step_progress(
            quest_name,
            steps,
            turn_in_idx,
            status="in_progress",
            requirements=requirements,
            quest_stage=quest_stage,
        )
        return turn_in_idx

    async def _navigate_to_any_room(
        self,
        qname: str,
        cur_key: Optional[str],
        dest_keys: list[str],
        *,
        mapper: Optional[Any] = None,
        secret_by_from_dir: Optional[dict[tuple[str, str], dict[str, Any]]] = None,
    ) -> tuple[bool, Optional[str], Optional[str]]:
        if not cur_key or not dest_keys or cur_key in dest_keys:
            return True, cur_key, None
        chosen_path = None
        char_lvl = self._char_level_for_path()
        now_utc = self._now_utc()
        for dk in dest_keys:
            p = find_shortest_path(
                self.db,
                cur_key,
                dk,
                avoid_dangerous=True,
                char_level=char_lvl,
                now_utc=now_utc,
            )
            if p is not None and (chosen_path is None or len(p) < len(chosen_path)):
                chosen_path = p
        if not chosen_path:
            return False, cur_key, "no_path"
        secret_map = secret_by_from_dir or {}
        step_from = cur_key
        for direction, next_key in chosen_path:
            se = secret_map.get((step_from, direction.lower()))
            if se and se.get("discover_command") and self._can_try_command(qname, se["discover_command"]):
                await self._send_quest_command(qname, se["discover_command"])
            if mapper is not None:
                ok_m, _ = await mapper.step_move(direction, expected_to_key=next_key)
                if not ok_m:
                    self._record_cmd_failure(qname, direction, "move_failed")
                    return False, step_from, "travel_failed"
            else:
                ok_g, _, err_g = await self._send_quest_command(qname, direction)
                if not ok_g:
                    return False, step_from, err_g
                rm = self.db.get_room(next_key)
                if rm:
                    self.db.update_character_vitals(
                        room_key=next_key,
                        room_vnum=rm["vnum"],
                        room_title=rm["title"],
                        room_area=rm["area"],
                    )
            step_from = next_key
        st_after = self.db.get_character_state()
        return True, st_after.get("room_key") or step_from, None

    def _extract_room_lever_commands(
        self,
        quest_name: str,
        cur_key: Optional[str],
        quest_text: str = "",
    ) -> list[str]:
        """Find documented pull/push/turn object commands from room descriptions & quest story (never invent blindly)."""
        if not cur_key:
            return []
        rm = self.db.get_room(cur_key)
        desc = str(rm.get("description") or "") if rm else ""
        if not desc:
            return []
        cmds: list[str] = []
        desc_low = desc.lower()

        # 1. Explicit verb + object pairs in room description itself
        for m in SCRIPTED_LEVER_RE.finditer(desc):
            verb = m.group("verb").lower()
            obj_words = [w for w in m.group("obj").strip().split() if w.lower() not in ("a", "an", "the")]
            if not obj_words:
                continue
            obj_kw = obj_words[-1].strip(".,!?;:").lower()
            cmd = f"{verb} {obj_kw}"
            if cmd not in cmds and self._can_try_command(quest_name, cmd):
                cmds.append(cmd)

        # 2. Explicit verb + object in quest story whose object is actually present in room description
        for m in SCRIPTED_LEVER_RE.finditer(quest_text or ""):
            verb = m.group("verb").lower()
            obj_words = [w for w in m.group("obj").strip().split() if w.lower() not in ("a", "an", "the")]
            if not obj_words:
                continue
            obj_kw = obj_words[-1].strip(".,!?;:").lower()
            if obj_kw in desc_low:
                cmd = f"{verb} {obj_kw}"
                if cmd not in cmds and self._can_try_command(quest_name, cmd):
                    cmds.append(cmd)
        return cmds

    async def _execute_quest_combat(
        self,
        quest: dict[str, Any],
        target_mob: str,
        *,
        cur_key: Optional[str] = None,
        combat: Optional[Any] = None,
        skills: Optional[Any] = None,
        bosses: Optional[Any] = None,
        max_rounds: int = 30,
    ) -> dict[str, Any]:
        """Fight quest mob/boss using multi-round CombatEngine + SkillsManager + BossEngine when available."""
        qname = quest["name"]
        mob_kw = _mob_kw(target_mob)
        eff_combat = combat if combat is not None else self.combat
        eff_bosses = bosses if bosses is not None else (
            self.bosses if self.bosses is not None else getattr(eff_combat, "bosses", None)
        )
        eff_skills = skills if skills is not None else (
            self.skills if self.skills is not None else getattr(eff_bosses, "skills", None)
        )

        # Backwards-compatible fallback when no CombatEngine is wired (e.g., standalone unit tests)
        if eff_combat is None:
            cmd_kill = f"kill {mob_kw}"
            if not self._can_try_command(qname, cmd_kill):
                return {"ok": False, "reason": "kill_on_cooldown", "command": cmd_kill}
            ok_k, k_lines, err_k = await self._send_quest_command(qname, cmd_kill)
            if not ok_k:
                return {"ok": False, "reason": err_k, "command": cmd_kill, "lines": k_lines}
            joined_k = "\n".join(strip_ansi(l) for l in k_lines)
            if NON_PROGRESS_ERROR_RE.search(joined_k):
                self._record_cmd_failure(qname, cmd_kill, "mob_not_here")
                return {"ok": False, "reason": "mob_not_here", "command": cmd_kill, "lines": k_lines}
            killed = bool(
                "dead!!" in joined_k.lower()
                or f"{target_mob.lower()} is dead" in joined_k.lower()
                or QUEST_COMPLETE_RE.search(joined_k)
            )
            return {
                "ok": True,
                "killed": killed,
                "outcome": "victory" if killed else "engaged",
                "command": cmd_kill,
                "lines": k_lines,
                "joined": joined_k,
            }

        # Full BossEngine readiness + pre-combat buffs + verified style selection
        st = self.db.get_character_state()
        is_boss_target = False
        allow_flee_opt: Optional[bool] = None
        if eff_bosses is not None and not st.get("in_combat") and eff_combat.active_fight is None:
            danger = eff_bosses.compute_mob_danger(
                target_mob,
                area=quest.get("target_area") or st.get("room_area"),
                room_key=cur_key or st.get("room_key"),
            )
            is_boss_target = bool(
                danger.is_boss_or_hard
                or danger.far_stronger
                or str(quest.get("source_type") or "") == "catalog"
            )
            if is_boss_target:
                rd = eff_bosses.check_readiness(
                    target_mob,
                    target_room_key=cur_key or st.get("room_key"),
                )
                if not rd.get("ready", True):
                    # Try out-of-combat heal once if only HP was low
                    failed_chk = set(rd.get("failed_checks") or [])
                    if any("hp_below" in f for f in failed_chk) and hasattr(self.survival, "cast_best_out_of_combat_heal"):
                        hp_m = int(st.get("hp_max") or 0)
                        if hp_m > 0:
                            await self.survival.cast_best_out_of_combat_heal(target_hp=hp_m)
                            rd = eff_bosses.check_readiness(
                                target_mob,
                                target_room_key=self.db.get_character_state().get("room_key"),
                            )
                    if not rd.get("ready", True):
                        return {
                            "ok": False,
                            "reason": f"boss_not_ready:{'; '.join(rd.get('reasons') or [])}",
                            "readiness": rd,
                        }
                await eff_bosses.apply_pre_combat_buffs()

        if hasattr(eff_combat, "get_verified_combat_styles") and hasattr(eff_combat, "choose_recommended_combat_style"):
            st_style = self.db.get_character_state()
            verified_styles = eff_combat.get_verified_combat_styles()
            if verified_styles and not st_style.get("in_combat"):
                rec_style = eff_combat.choose_recommended_combat_style(
                    st_style,
                    target_mob=target_mob,
                    is_boss=is_boss_target,
                )
                if rec_style:
                    await eff_combat.set_combat_style(rec_style)

        all_lines: list[str] = []
        cmds_used: list[str] = []
        prev_victory_ts = (eff_combat.last_victory_info or {}).get("ended_ts") if hasattr(eff_combat, "last_victory_info") else None
        last_cmd = f"kill {mob_kw}"
        saw_mob_kill = False
        terminal_outcome = "ongoing"

        for _rnd in range(max(1, int(max_rounds))):
            st_loop = self.db.get_character_state()
            if self.survival.corpse_time_remaining() is not None or (st_loop.get("hp_cur") is not None and int(st_loop["hp_cur"]) <= 0):
                terminal_outcome = "death"
                break
            in_combat_now = bool(st_loop.get("in_combat")) or (eff_combat.active_fight is not None)
            if eff_skills is not None and hasattr(eff_skills, "build_combat_rotation"):
                try:
                    rot = eff_skills.build_combat_rotation(
                        target_mob=target_mob,
                        in_combat=in_combat_now,
                    )
                except TypeError:
                    rot = eff_skills.build_combat_rotation()
                actions = list(getattr(rot, "combat_actions", rot) or [])
            else:
                from dod_bot_pkg.skills import CombatActionSpec
                actions = [
                    CombatActionSpec(
                        command_template="kill {target}",
                        cooldown_key="kill",
                        resource_cost=0,
                        requires_bp_safe=False,
                        skill_name="kill",
                    )
                ]

            step_res = await eff_combat.run_combat_step(
                mob_kw,
                actions,
                allow_flee=allow_flee_opt,
            )
            act_cmd = step_res.get("action")
            if act_cmd:
                last_cmd = str(act_cmd)
                cmds_used.append(last_cmd)
            step_lines = list(step_res.get("lines") or [])
            all_lines.extend(step_lines)
            joined_step = "\n".join(strip_ansi(l) for l in step_lines)

            step_out = str(step_res.get("outcome") or "")
            if step_out in ("fled", "recalled_instead_of_flee"):
                terminal_outcome = step_out
                break
            if step_out in ("blocked_by_boss_readiness", "guard_hunting_disabled", "roaming_aggro_avoided"):
                return {
                    "ok": False,
                    "reason": str(step_res.get("reason") or step_out),
                    "outcome": step_out,
                    "command": last_cmd,
                    "lines": all_lines,
                }
            if step_out == "no_action_available":
                # Check if fight failed because target isn't in room
                fight_obj = getattr(eff_combat, "active_fight", None)
                failed_str = " ".join(getattr(fight_obj, "actions", []) or []) if fight_obj else ""
                if (
                    "not here" in failed_str.lower()
                    or "aren't here" in failed_str.lower()
                    or "nobody here" in failed_str.lower()
                ):
                    self._record_cmd_failure(qname, f"kill {mob_kw}", "mob_not_here")
                    return {
                        "ok": False,
                        "reason": "mob_not_here",
                        "command": f"kill {mob_kw}",
                        "lines": all_lines,
                    }
                if self.survival.corpse_time_remaining() is not None:
                    terminal_outcome = "death"
                    break
                return {
                    "ok": False,
                    "reason": "combat_no_action_available",
                    "command": last_cmd,
                    "lines": all_lines,
                }

            if NON_PROGRESS_ERROR_RE.search(joined_step):
                self._record_cmd_failure(qname, last_cmd, "mob_not_here")
                return {"ok": False, "reason": "mob_not_here", "command": last_cmd, "lines": all_lines}

            # Check victory signals across lines or CombatEngine active_fight / last_victory_info state
            cur_victory = getattr(eff_combat, "last_victory_info", None)
            victory_updated = bool(
                cur_victory is not None and cur_victory.get("ended_ts") != prev_victory_ts
            )
            if (
                "dead!!" in joined_step.lower()
                or f"{target_mob.lower()} is dead" in joined_step.lower()
                or QUEST_COMPLETE_RE.search(joined_step)
                or victory_updated
            ):
                saw_mob_kill = True
                terminal_outcome = "victory"
                # Ensure CombatEngine doesn't leave an open fight after kill line without XP line
                if getattr(eff_combat, "active_fight", None) is not None and not self.db.get_character_state().get("in_combat"):
                    eff_combat._finalize_fight("victory")
                break
            if self.survival.corpse_time_remaining() is not None or (
                self.db.get_character_state().get("hp_cur") is not None
                and int(self.db.get_character_state()["hp_cur"]) <= 0
            ):
                terminal_outcome = "death"
                break
            if eff_combat.active_fight is None and not self.db.get_character_state().get("in_combat") and step_out == "ok":
                # Fight closed cleanly during this round
                saw_mob_kill = True
                terminal_outcome = "victory"
                break

        # Record skill performance post-fight when CombatEngine isn't wired with Brain's on_fight_finished
        if (
            eff_skills is not None
            and getattr(eff_combat, "_on_fight_finished", None) is None
            and hasattr(eff_skills, "record_post_fight")
            and cmds_used
        ):
            vi = getattr(eff_combat, "last_victory_info", None) or {}
            eff_skills.record_post_fight(
                mob_name=str(vi.get("mob_name") or target_mob),
                actions=cmds_used,
                damage_dealt_events=max(1, len(cmds_used)),
                damage_taken=0,
                resource_used=0,
                time_to_kill_sec=max(1.0, float(len(cmds_used))),
                xp_gained=int(vi.get("xp_gained") or 0),
                result="victory" if saw_mob_kill else terminal_outcome,
            )

        joined_all = "\n".join(strip_ansi(l) for l in all_lines)
        return {
            "ok": True,
            "killed": saw_mob_kill,
            "outcome": terminal_outcome,
            "command": last_cmd,
            "commands": cmds_used,
            "lines": all_lines,
            "joined": joined_all,
        }

    # ------------------------------------------------------------------
    # 4. Execute Quest Step (Classify -> Resolve -> Route -> Solve -> Verify)
    # ------------------------------------------------------------------
    async def run_quest_step(
        self,
        *,
        target_quest: Optional[str] = None,
        mapper: Optional[Any] = None,
        combat: Optional[Any] = None,
        skills: Optional[Any] = None,
        bosses: Optional[Any] = None,
    ) -> dict[str, Any]:
        await self.ensure_quest_help_read()
        st = self.db.get_character_state()

        quest: Optional[dict[str, Any]] = None
        if target_quest:
            q = self.db.get_quest(target_quest)
            if q:
                safe, reason, should_abandon = self.evaluate_quest_safety(q, st)
                if not safe and should_abandon:
                    ab_res = await self.maybe_abandon_unsafe_quest(q["name"], reason)
                    return {"executed": False, "quest": q["name"], "reason": reason, **ab_res}
                if self.is_quest_eligible(q, st)[0]:
                    quest = q
        if quest is None:
            quest = self.get_next_eligible_quest(st)
        if quest is None:
            return {"executed": False, "reason": "no_eligible_quest"}

        qname = quest["name"]
        req = self._quest_requirements(quest)
        qtype = quest.get("quest_type") or req.get("quest_type")
        if not qtype:
            classified = self.classify_and_extract_quest(quest.get("raw_assignment_text") or quest.get("raw_line") or qname)
            qtype = classified["quest_type"]
            ent = classified["entities"]
            req.setdefault("quest_type", qtype)
            req.setdefault("pattern_id", classified.get("pattern_id"))
            req.setdefault("target_npc", ent.get("npc"))
            req.setdefault("target_room", ent.get("room"))
            req.setdefault("target_count", ent.get("count", 1))
            req.setdefault("target_phrase", ent.get("phrase"))
            self.db.update_quest_status(qname, quest.get("status") or "in_progress", quest_type=qtype, requirements=req)

        if qtype == "other":
            steps_chk = self._load_quest_steps(quest)
            has_explicit_multi = any(
                s.get("step") in ("riddle", "turn_in", "scripted_interaction")
                for s in steps_chk
            )
            if not has_explicit_multi:
                self.db.mark_quest_needs_review(qname, "unknown_quest_type")
                alt = self.get_next_eligible_quest(st)
                return {
                    "executed": False,
                    "quest": qname,
                    "needs_review": True,
                    "reason": "unknown_quest_type",
                    "fallback_quest": alt["name"] if alt and alt["name"] != qname else None,
                }

        if quest.get("status") == "pending":
            self.db.update_quest_status(qname, "in_progress")

        steps = self._load_quest_steps(quest)
        cur_step_idx = self._first_pending_step_index(steps, int(quest.get("current_step_index") or 0))

        target_mob = quest.get("target_mob") or req.get("target_mob")
        target_item = quest.get("target_item") or req.get("target_item")
        target_npc = req.get("target_npc")
        target_room = req.get("target_room")
        target_count = int(req.get("target_count") or 1)
        progress_count = int(req.get("progress_count") or 0)
        target_phrase = req.get("target_phrase")

        resolved = self.resolve_quest_targets(quest)
        cur_key = st.get("room_key")

        cur_stage = str(quest.get("quest_stage") or "").strip().lower()
        if (
            req.get("awaiting_completion_verification")
            or cur_stage in ("item_given", "npc_acknowledged")
        ):
            return {
                "executed": True,
                "quest": qname,
                "completed": False,
                "awaiting_completion": True,
                "step": "turn_in" if any(s.get("step") == "turn_in" for s in steps) else (qtype or "turn_in"),
                "stage": cur_stage or ("item_given" if req.get("item_given") else "npc_acknowledged"),
                "reason": "awaiting_authoritative_completion",
            }

        # Handle explicit turn_in step when current_step_index points at turn_in
        if cur_step_idx < len(steps) and steps[cur_step_idx].get("step") == "turn_in":
            turn_step = steps[cur_step_idx]
            if req.get("item_given"):
                return {
                    "executed": True,
                    "quest": qname,
                    "completed": False,
                    "awaiting_completion": True,
                    "step": "turn_in",
                    "stage": cur_stage or "item_given",
                    "reason": "awaiting_authoritative_completion",
                }
            turn_npc = turn_step.get("npc") or req.get("return_npc") or target_npc
            turn_item = turn_step.get("item") or target_item
            turn_dests: list[str] = []
            if turn_npc:
                for nr in self.db.conn.execute(
                    "SELECT DISTINCT room_key FROM mob_spawns WHERE LOWER(mob_name) LIKE ?",
                    (f"%{str(turn_npc).lower()}%",),
                ).fetchall():
                    if nr["room_key"] not in turn_dests:
                        turn_dests.append(nr["room_key"])
                for qg in self.db.conn.execute(
                    "SELECT room_key FROM quest_givers WHERE LOWER(mob_name) LIKE ?",
                    (f"%{str(turn_npc).lower()}%",),
                ).fetchall():
                    if qg["room_key"] not in turn_dests:
                        turn_dests.append(qg["room_key"])
            if not turn_dests:
                for r in resolved["npc_rooms"]:
                    if r.get("room_key") and r["room_key"] not in turn_dests:
                        turn_dests.append(r["room_key"])
            if not turn_dests and quest.get("giver_room_key"):
                turn_dests.append(str(quest["giver_room_key"]))

            secret_by_from_dir = {
                (se["from_room_key"], str(se["direction"]).lower()): se
                for se in resolved["secret_exits"]
            }
            if cur_key and turn_dests and cur_key not in turn_dests:
                ok_nav, cur_key, nav_err = await self._navigate_to_any_room(
                    qname, cur_key, turn_dests, mapper=mapper, secret_by_from_dir=secret_by_from_dir
                )
                if not ok_nav:
                    return {"executed": False, "quest": qname, "step": "turn_in", "reason": nav_err}

            cmd_turn: str
            confirmed_cmds = [str(c).lower() for c in (self._quest_help_rules.get("commands") or [])]
            if turn_item and turn_npc:
                ikw = str(turn_item).split()[-1].strip(".,!?;:").lower()
                nkw = str(turn_npc).split()[-1].strip(".,!?;:").lower()
                cmd_turn = f"give {ikw} {nkw}"
            elif "quest complete" in confirmed_cmds:
                cmd_turn = "quest complete"
            elif "complete" in confirmed_cmds:
                cmd_turn = "complete"
            elif "turnin" in confirmed_cmds:
                cmd_turn = "turnin"
            else:
                cmd_turn = "say complete"

            ok_t, t_lines, err_t = await self._send_quest_command(qname, cmd_turn)
            if not ok_t:
                return {"executed": False, "quest": qname, "step": "turn_in", "reason": err_t}
            joined_t = "\n".join(strip_ansi(l) for l in t_lines)
            if NON_PROGRESS_ERROR_RE.search(joined_t):
                self._record_cmd_failure(qname, cmd_turn, "turn_in_failed")
                return {"executed": False, "quest": qname, "step": "turn_in", "reason": "turn_in_failed"}
            if self._is_authoritative_completion_text(joined_t):
                turn_step["done"] = True
                rew = self._extract_reward_from_text(joined_t, quest.get("rewards_text")) or "quest_turned_in"
                pnums = self._extract_numeric_rewards(joined_t)
                self._complete_quest(
                    quest,
                    rewards_text=rew,
                    xp_gained=pnums["xp"] or None,
                    glory_gained=pnums["glory"] or None,
                    qp_gained=pnums["qp"] or None,
                    gold_gained=pnums["gold"] or None,
                )
                return {
                    "executed": True,
                    "quest": qname,
                    "completed": True,
                    "step": "turn_in",
                    "rewards": rew,
                    "command": cmd_turn,
                }
            low_t = joined_t.lower()
            saw_give = "you give " in low_t
            saw_ack = bool(NPC_ACK_ONLY_RE.search(joined_t))
            if saw_give or saw_ack:
                if saw_give:
                    req["item_given"] = True
                if saw_ack:
                    req["npc_acknowledged"] = True
                req["awaiting_completion_verification"] = True
                stage_now = "item_given" if saw_give else "npc_acknowledged"
                turn_step["done"] = True
                self._save_step_progress(
                    qname,
                    steps,
                    len(steps),
                    status="in_progress",
                    requirements=req,
                    quest_stage=stage_now,
                )
                return {
                    "executed": True,
                    "quest": qname,
                    "completed": False,
                    "awaiting_completion": True,
                    "step": "turn_in",
                    "stage": stage_now,
                    "command": cmd_turn,
                }
            self.db.update_quest_status(
                qname,
                "in_progress",
                requirements=req,
                quest_stage="command_sent",
            )
            return {
                "executed": True,
                "quest": qname,
                "completed": False,
                "step": "turn_in",
                "stage": "command_sent",
                "command": cmd_turn,
            }

        # Determine destination rooms ordered by quest type specificity
        dest_keys: list[str] = []
        if qtype in ("deliver_item", "speak_phrase") and resolved["npc_rooms"]:
            for r in resolved["npc_rooms"]:
                if r.get("room_key") and r["room_key"] not in dest_keys:
                    dest_keys.append(r["room_key"])
        elif qtype == "visit_location" and resolved["target_rooms"]:
            for r in resolved["target_rooms"]:
                if r.get("room_key") and r["room_key"] not in dest_keys:
                    dest_keys.append(r["room_key"])
        if not dest_keys:
            for r in resolved["spawn_rooms"]:
                if r.get("room_key") and r["room_key"] not in dest_keys:
                    dest_keys.append(r["room_key"])
        if not dest_keys:
            for r in resolved["hidden_item_rooms"]:
                if r.get("room_key") and r["room_key"] not in dest_keys:
                    dest_keys.append(r["room_key"])
        if not dest_keys:
            for r in resolved["target_rooms"] + resolved["catalog_rooms"]:
                if r.get("room_key") and r["room_key"] not in dest_keys:
                    dest_keys.append(r["room_key"])
        if not dest_keys:
            for r in resolved["area_rooms"]:
                rk = r.get("room_key")
                if rk and rk != cur_key and rk not in dest_keys:
                    dest_keys.append(rk)
        if not dest_keys:
            for r in resolved["npc_rooms"]:
                if r.get("room_key") and r["room_key"] not in dest_keys:
                    dest_keys.append(r["room_key"])

        secret_by_from_dir = {
            (se["from_room_key"], str(se["direction"]).lower()): se
            for se in resolved["secret_exits"]
        }

        # Step: travel_location (only while travel_location isn't marked done yet)
        travel_step_idx = next((i for i, s in enumerate(steps) if s.get("step") == "travel_location" and not s.get("done")), None)
        if travel_step_idx is not None:
            if cur_key and dest_keys and cur_key not in dest_keys:
                ok_nav, cur_key, nav_err = await self._navigate_to_any_room(
                    qname, cur_key, dest_keys, mapper=mapper, secret_by_from_dir=secret_by_from_dir
                )
                if not ok_nav:
                    if nav_err == "travel_failed":
                        return {"executed": False, "quest": qname, "reason": "travel_failed"}
                    if nav_err != "no_path":
                        return {"executed": False, "quest": qname, "reason": nav_err}
                else:
                    steps[travel_step_idx]["done"] = True
                    cur_step_idx = self._first_pending_step_index(steps, travel_step_idx + 1)
                    self._save_step_progress(qname, steps, cur_step_idx, requirements=req)
            else:
                steps[travel_step_idx]["done"] = True
                cur_step_idx = self._first_pending_step_index(steps, travel_step_idx + 1)
                self._save_step_progress(qname, steps, cur_step_idx, requirements=req)

        # Step: check hidden discoveries + documented room levers (`pull`/`push`/`turn`)
        hidden_idx = next((i for i, s in enumerate(steps) if s.get("step") == "check_hidden_discoveries" and not s.get("done")), None)
        sent_hidden_cmds: set[str] = set()
        if cur_key:
            for sd in resolved["secret_discoveries"]:
                if sd.get("room_key") == cur_key and sd.get("command_used"):
                    cmd = sd["command_used"]
                    if self._can_try_command(qname, cmd) and cmd.lower() not in sent_hidden_cmds:
                        sent_hidden_cmds.add(cmd.lower())
                        ok_sd, sd_lines, _ = await self._send_quest_command(qname, cmd)
                        if ok_sd:
                            joined_sd = "\n".join(strip_ansi(l) for l in sd_lines)
                            if self._is_authoritative_completion_text(joined_sd) and not self._has_pending_turn_in(steps):
                                rew = self._extract_reward_from_text(joined_sd, quest.get("rewards_text"))
                                self._complete_quest(quest, rewards_text=rew)
                                return {"executed": True, "quest": qname, "completed": True, "rewards": rew, "command": cmd}
            if hidden_idx is not None:
                quest_story_txt = str(quest.get("raw_assignment_text") or quest.get("raw_line") or "")
                for lev_cmd in self._extract_room_lever_commands(qname, cur_key, quest_story_txt):
                    if lev_cmd.lower() in sent_hidden_cmds:
                        continue
                    sent_hidden_cmds.add(lev_cmd.lower())
                    ok_lv, lv_lines, _ = await self._send_quest_command(qname, lev_cmd)
                    if ok_lv:
                        joined_lv = "\n".join(strip_ansi(l) for l in lv_lines)
                        self.db.record_secret_discovery(
                            cur_key,
                            lev_cmd.split()[-1],
                            lev_cmd,
                            joined_lv[:300],
                        )
                        if self._is_authoritative_completion_text(joined_lv) and not self._has_pending_turn_in(steps):
                            rew = self._extract_reward_from_text(joined_lv, quest.get("rewards_text"))
                            self._complete_quest(quest, rewards_text=rew)
                            return {"executed": True, "quest": qname, "completed": True, "rewards": rew, "command": lev_cmd}
        if hidden_idx is not None:
            steps[hidden_idx]["done"] = True
            cur_step_idx = self._first_pending_step_index(steps, hidden_idx + 1)
            self._save_step_progress(qname, steps, cur_step_idx, requirements=req)

        # Step: scripted_interaction (`ask <npc> <topic>`, `say <phrase>`, `give <item> <npc>`, `pull/push/turn <obj>`)
        script_idx = next((i for i, s in enumerate(steps) if s.get("step") == "scripted_interaction" and not s.get("done")), None)
        while script_idx is not None:
            s_step = steps[script_idx]
            s_act = str(s_step.get("action") or "").lower()
            s_cmd: Optional[str] = None
            if s_act == "ask" and s_step.get("npc") and s_step.get("topic"):
                npc_kw = _mob_kw(str(s_step["npc"]))
                s_cmd = f"ask {npc_kw} {str(s_step['topic']).strip()}"
            elif s_act == "say" and s_step.get("phrase"):
                s_cmd = f"say {str(s_step['phrase']).strip()}"
            elif s_act == "give" and s_step.get("item") and s_step.get("npc"):
                ikw = str(s_step["item"]).split()[-1].strip(".,!?;:").lower()
                nkw = _mob_kw(str(s_step["npc"]))
                s_cmd = f"give {ikw} {nkw}"
            elif s_act == "lever" and s_step.get("verb") and s_step.get("object"):
                obj_kw = str(s_step["object"]).split()[-1].strip(".,!?;:").lower()
                s_cmd = f"{str(s_step['verb']).lower()} {obj_kw}"
            elif s_step.get("command"):
                s_cmd = str(s_step["command"]).strip()

            if s_cmd and self._can_try_command(qname, s_cmd):
                ok_si, si_lines, err_si = await self._send_quest_command(qname, s_cmd)
                if not ok_si:
                    return {"executed": False, "quest": qname, "step": "scripted_interaction", "command": s_cmd, "reason": err_si}
                joined_si = "\n".join(strip_ansi(l) for l in si_lines)
                if NON_PROGRESS_ERROR_RE.search(joined_si):
                    self._record_cmd_failure(qname, s_cmd, "scripted_interaction_failed")
                    return {"executed": False, "quest": qname, "step": "scripted_interaction", "command": s_cmd, "reason": "scripted_interaction_failed"}
                # If NPC dialogue emits a riddle dynamically, attach it to pending riddle step / solve_riddle!
                m_dyn_rid = RIDDLE_QUESTION_RE.search(joined_si)
                if m_dyn_rid:
                    dyn_q = (m_dyn_rid.group("q1") or m_dyn_rid.group("q2") or m_dyn_rid.group("q3") or "").strip()
                    if dyn_q:
                        req["riddle_question"] = dyn_q
                        for rs in steps:
                            if rs.get("step") == "riddle" and not rs.get("question"):
                                rs["question"] = dyn_q
                s_step["done"] = True
                next_idx = self._first_pending_step_index(steps, script_idx + 1)
                self._save_step_progress(qname, steps, next_idx, requirements=req)
                if self._is_authoritative_completion_text(joined_si) and not self._has_pending_turn_in(steps):
                    rew = self._extract_reward_from_text(joined_si, quest.get("rewards_text")) or "scripted_completed"
                    self._complete_quest(quest, rewards_text=rew)
                    return {"executed": True, "quest": qname, "completed": True, "step": "scripted_interaction", "command": s_cmd, "rewards": rew}
            else:
                s_step["done"] = True
                self._save_step_progress(qname, steps, self._first_pending_step_index(steps, script_idx + 1), requirements=req)
            script_idx = next((i for i, s in enumerate(steps) if s.get("step") == "scripted_interaction" and not s.get("done")), None)

        # Step: riddle (when explicit riddle step is pending)
        riddle_idx = next((i for i, s in enumerate(steps) if s.get("step") == "riddle" and not s.get("done")), None)
        if riddle_idx is not None:
            r_step = steps[riddle_idx]
            riddle_q = str(
                r_step.get("question")
                or r_step.get("riddle_text")
                or req.get("riddle_question")
                or ""
            ).strip()
            if not riddle_q and cur_key:
                cur_rm = self.db.get_room(cur_key)
                if cur_rm and cur_rm.get("description"):
                    m_rm_rid = RIDDLE_QUESTION_RE.search(str(cur_rm["description"]))
                    if m_rm_rid:
                        riddle_q = (m_rm_rid.group("q1") or m_rm_rid.group("q2") or m_rm_rid.group("q3") or "").strip()
            if not riddle_q:
                self.db.mark_quest_needs_review(qname, "missing_riddle_question")
                return {"executed": False, "quest": qname, "needs_review": True, "reason": "missing_riddle_question"}

            cmd_tpl = str(r_step.get("command_template") or "say {answer}")
            r_res = await self.solve_riddle(
                riddle_q,
                source=qname,
                command_template=cmd_tpl,
                area=quest.get("target_area") or st.get("room_area"),
                room_key=cur_key,
            )
            if r_res.get("solved"):
                r_step["done"] = True
                next_idx = self._first_pending_step_index(steps, riddle_idx + 1)
                self._save_step_progress(qname, steps, next_idx, requirements=req)
                joined_r = "\n".join(strip_ansi(l) for l in (r_res.get("lines") or []))
                if self._is_authoritative_completion_text(joined_r) or (next_idx >= len(steps) and not AUTHORITATIVE_NOT_COMPLETE_RE.search(joined_r)):
                    rew = self._extract_reward_from_text(joined_r, quest.get("rewards_text")) or "riddle_solved"
                    self._complete_quest(quest, rewards_text=rew)
                    return {"executed": True, "quest": qname, "completed": True, "step": "riddle", "riddle": r_res, "rewards": rew}
                return {
                    "executed": True,
                    "quest": qname,
                    "completed": False,
                    "step": "riddle",
                    "riddle": r_res,
                    "current_step_index": next_idx,
                }
            if r_res.get("needs_review") or r_res.get("reason") in (
                "no_known_answer",
                "no_untried_noun_candidates",
                "riddle_unsolved_needs_review",
            ):
                self.db.mark_quest_needs_review(qname, "unsolved_riddle")
                return {
                    "executed": False,
                    "quest": qname,
                    "needs_review": True,
                    "reason": r_res.get("reason") or "unsolved_riddle",
                    "riddle": r_res,
                }
            return {
                "executed": False,
                "quest": qname,
                "step": "riddle",
                "reason": r_res.get("reason", "riddle_failed"),
                "riddle": r_res,
            }

        # Handle visit_location on arrival
        if qtype == "visit_location":
            has_dest_hint = bool(
                quest.get("room_hint")
                or req.get("target_room")
                or quest.get("target_area")
            )
            arrived = bool(
                cur_key
                and (
                    (cur_key in dest_keys)
                    if dest_keys
                    else (not has_dest_hint)
                )
            )
            if arrived:
                if self._has_pending_turn_in(steps):
                    nxt = self._mark_steps_done_before_turn_in(qname, steps, requirements=req)
                    return {"executed": True, "quest": qname, "completed": False, "step": "visit_location", "next_step": "turn_in", "current_step_index": nxt}
                rew = quest.get("rewards_text") or "location_visited"
                self._complete_quest(quest, rewards_text=rew)
                return {"executed": True, "quest": qname, "completed": True, "rewards": rew, "quest_type": qtype}
            self.db.mark_quest_needs_review(qname, "visit_destination_unreachable")
            return {"executed": False, "quest": qname, "needs_review": True, "reason": "visit_destination_unreachable"}

        # Handle speak_phrase
        if qtype == "speak_phrase":
            if (
                req.get("awaiting_completion_verification")
                or req.get("npc_acknowledged")
                or str(quest.get("quest_stage") or "").strip().lower() == "npc_acknowledged"
            ) and not self._has_pending_turn_in(steps):
                return {
                    "executed": True,
                    "quest": qname,
                    "completed": False,
                    "awaiting_completion": True,
                    "step": "speak_phrase",
                    "stage": str(quest.get("quest_stage") or "npc_acknowledged"),
                    "reason": "awaiting_authoritative_completion",
                }
            if not target_phrase:
                self.db.mark_quest_needs_review(qname, "missing_speak_phrase")
                return {"executed": False, "quest": qname, "needs_review": True, "reason": "missing_speak_phrase"}
            cmd_say = f"say {target_phrase}"
            ok_s, s_lines, err_s = await self._send_quest_command(qname, cmd_say)
            if not ok_s:
                alt = self.get_next_eligible_quest(st)
                return {
                    "executed": False,
                    "quest": qname,
                    "reason": err_s,
                    "fallback_quest": alt["name"] if alt and alt["name"] != qname else None,
                }
            joined_s = "\n".join(strip_ansi(l) for l in s_lines)
            if NON_PROGRESS_ERROR_RE.search(joined_s):
                self._record_cmd_failure(qname, cmd_say, "npc_not_responding")
                return {"executed": False, "quest": qname, "reason": "npc_not_responding"}
            if self._is_authoritative_completion_text(joined_s):
                rew = self._extract_reward_from_text(joined_s, quest.get("rewards_text")) or "phrase_spoken"
                pnums = self._extract_numeric_rewards(joined_s)
                self._complete_quest(
                    quest,
                    rewards_text=rew,
                    xp_gained=pnums["xp"] or None,
                    glory_gained=pnums["glory"] or None,
                    qp_gained=pnums["qp"] or None,
                    gold_gained=pnums["gold"] or None,
                )
                return {"executed": True, "quest": qname, "completed": True, "rewards": rew, "command": cmd_say}
            if NPC_ACK_ONLY_RE.search(joined_s):
                req["npc_acknowledged"] = True
                if self._has_pending_turn_in(steps):
                    nxt = self._mark_steps_done_before_turn_in(
                        qname,
                        steps,
                        requirements=req,
                        quest_stage="npc_acknowledged",
                    )
                    return {
                        "executed": True,
                        "quest": qname,
                        "completed": False,
                        "awaiting_completion": True,
                        "step": "speak_phrase",
                        "next_step": "turn_in",
                        "stage": "npc_acknowledged",
                        "current_step_index": nxt,
                        "command": cmd_say,
                    }
                req["awaiting_completion_verification"] = True
                self.db.update_quest_status(
                    qname,
                    "in_progress",
                    requirements=req,
                    quest_stage="npc_acknowledged",
                )
                return {
                    "executed": True,
                    "quest": qname,
                    "completed": False,
                    "awaiting_completion": True,
                    "step": "speak_phrase",
                    "stage": "npc_acknowledged",
                    "command": cmd_say,
                }
            self.db.update_quest_status(
                qname,
                "in_progress",
                requirements=req,
                quest_stage="command_sent",
            )
            return {"executed": True, "quest": qname, "completed": False, "stage": "command_sent", "command": cmd_say}

        # Handle deliver_item
        if qtype == "deliver_item":
            cur_del_stage = str(quest.get("quest_stage") or "").strip().lower()
            if (
                req.get("awaiting_completion_verification")
                or req.get("item_given")
                or cur_del_stage in ("item_given", "npc_acknowledged")
            ):
                return {
                    "executed": True,
                    "quest": qname,
                    "completed": False,
                    "awaiting_completion": True,
                    "step": "deliver_item",
                    "stage": cur_del_stage or ("item_given" if req.get("item_given") else "npc_acknowledged"),
                    "reason": "awaiting_authoritative_completion",
                }
            if not (target_item and target_npc):
                self.db.mark_quest_needs_review(qname, "missing_deliver_entities")
                return {"executed": False, "quest": qname, "needs_review": True, "reason": "missing_deliver_entities"}
            item_kw = str(target_item).split()[-1].strip(".,!?;:").lower()
            npc_kw = _mob_kw(str(target_npc))
            cmd_give = f"give {item_kw} {npc_kw}"
            ok_gv, gv_lines, err_gv = await self._send_quest_command(qname, cmd_give)
            if not ok_gv:
                alt = self.get_next_eligible_quest(st)
                return {
                    "executed": False,
                    "quest": qname,
                    "reason": err_gv,
                    "fallback_quest": alt["name"] if alt and alt["name"] != qname else None,
                }
            joined_gv = "\n".join(strip_ansi(l) for l in gv_lines)
            if NON_PROGRESS_ERROR_RE.search(joined_gv) or "aren't carrying" in joined_gv.lower() or "don't have" in joined_gv.lower():
                self._record_cmd_failure(qname, cmd_give, "deliver_failed")
                return {"executed": False, "quest": qname, "reason": "deliver_failed"}
            if self._is_authoritative_completion_text(joined_gv):
                rew = self._extract_reward_from_text(joined_gv, quest.get("rewards_text")) or "item_delivered"
                pnums = self._extract_numeric_rewards(joined_gv)
                self._complete_quest(
                    quest,
                    rewards_text=rew,
                    xp_gained=pnums["xp"] or None,
                    glory_gained=pnums["glory"] or None,
                    qp_gained=pnums["qp"] or None,
                    gold_gained=pnums["gold"] or None,
                )
                return {"executed": True, "quest": qname, "completed": True, "rewards": rew, "command": cmd_give}
            low_gv = joined_gv.lower()
            saw_give_gv = "you give " in low_gv
            saw_ack_gv = bool(NPC_ACK_ONLY_RE.search(joined_gv))
            if saw_give_gv or saw_ack_gv:
                if saw_give_gv:
                    req["item_given"] = True
                if saw_ack_gv:
                    req["npc_acknowledged"] = True
                req["awaiting_completion_verification"] = True
                stage_gv = "item_given" if saw_give_gv else "npc_acknowledged"
                if self._has_pending_turn_in(steps):
                    nxt = self._mark_steps_done_before_turn_in(
                        qname,
                        steps,
                        requirements=req,
                        quest_stage=stage_gv,
                    )
                    return {
                        "executed": True,
                        "quest": qname,
                        "completed": False,
                        "awaiting_completion": True,
                        "step": "deliver_item",
                        "next_step": "turn_in",
                        "stage": stage_gv,
                        "current_step_index": nxt,
                        "command": cmd_give,
                    }
                self.db.update_quest_status(
                    qname,
                    "in_progress",
                    requirements=req,
                    quest_stage=stage_gv,
                )
                return {
                    "executed": True,
                    "quest": qname,
                    "completed": False,
                    "awaiting_completion": True,
                    "step": "deliver_item",
                    "stage": stage_gv,
                    "command": cmd_give,
                }
            self.db.update_quest_status(
                qname,
                "in_progress",
                requirements=req,
                quest_stage="command_sent",
            )
            return {"executed": True, "quest": qname, "completed": False, "stage": "command_sent", "command": cmd_give}

        # Handle fetch_item / collect_items (slay dropping mob via multi-round CombatEngine if needed, then get item up to target_count)
        if qtype in ("fetch_item", "collect_items") and target_item:
            kill_mob = target_mob or (resolved["drop_mobs"][0] if resolved["drop_mobs"] else None)
            if kill_mob and self._can_try_command(qname, f"kill {_mob_kw(kill_mob)}"):
                c_res = await self._execute_quest_combat(
                    quest,
                    kill_mob,
                    cur_key=cur_key,
                    combat=combat,
                    skills=skills,
                    bosses=bosses,
                )
                if c_res.get("ok"):
                    joined_km = c_res.get("joined") or ""
                    if self._is_authoritative_completion_text(joined_km) and not self._has_pending_turn_in(steps):
                        rew = self._extract_reward_from_text(joined_km, quest.get("rewards_text"))
                        self._complete_quest(quest, rewards_text=rew)
                        return {"executed": True, "quest": qname, "completed": True, "rewards": rew}

            kw = str(target_item).split()[-1].strip(".,!?;:").lower()
            cmd_get = f"get {kw}"
            if self._can_try_command(qname, cmd_get):
                ok_get, get_lines, err_get = await self._send_quest_command(qname, cmd_get)
                if ok_get:
                    joined_get = "\n".join(strip_ansi(l) for l in get_lines)
                    low_get = joined_get.lower()
                    if NON_PROGRESS_ERROR_RE.search(joined_get) or any(
                        tok in low_get for tok in ("there is no ", "see nothing", "cannot carry", "can't carry", "is not here", "aren't any")
                    ):
                        self._record_cmd_failure(qname, cmd_get, "item_not_found")
                        return {"executed": False, "quest": qname, "reason": "item_not_found"}
                    if self._is_authoritative_completion_text(joined_get) and not self._has_pending_turn_in(steps):
                        rew = self._extract_reward_from_text(joined_get, quest.get("rewards_text"))
                        self._complete_quest(quest, rewards_text=rew)
                        return {"executed": True, "quest": qname, "completed": True, "rewards": rew}
                    if "you get " in low_get or "you pick up " in low_get:
                        progress_count += 1
                        req["progress_count"] = progress_count
                        self.db.update_quest_status(qname, "in_progress", requirements=req)
                        if progress_count >= target_count:
                            if self._has_pending_turn_in(steps):
                                nxt = self._mark_steps_done_before_turn_in(qname, steps, requirements=req)
                                return {
                                    "executed": True,
                                    "quest": qname,
                                    "completed": False,
                                    "progress": progress_count,
                                    "target_count": target_count,
                                    "next_step": "turn_in",
                                    "current_step_index": nxt,
                                    "command": cmd_get,
                                }
                            rew = quest.get("rewards_text") or "items_collected"
                            self._complete_quest(quest, rewards_text=rew)
                            return {
                                "executed": True,
                                "quest": qname,
                                "completed": True,
                                "progress": progress_count,
                                "target_count": target_count,
                                "rewards": rew,
                                "command": cmd_get,
                            }
                        return {
                            "executed": True,
                            "quest": qname,
                            "completed": False,
                            "progress": progress_count,
                            "target_count": target_count,
                            "command": cmd_get,
                        }
                else:
                    alt = self.get_next_eligible_quest(st)
                    return {
                        "executed": False,
                        "quest": qname,
                        "reason": err_get,
                        "fallback_quest": alt["name"] if alt and alt["name"] != qname else None,
                    }

        # Fallback / primary item acquisition if generic quest has target_item
        if target_item and qtype not in ("fetch_item", "collect_items", "deliver_item"):
            kw = str(target_item).split()[-1].strip(".,!?;:").lower()
            cmd_get = f"get {kw}"
            if self._can_try_command(qname, cmd_get):
                ok_get, get_lines, err_get = await self._send_quest_command(qname, cmd_get)
                if ok_get:
                    joined_get = "\n".join(strip_ansi(l) for l in get_lines)
                    if self._is_authoritative_completion_text(joined_get) and not self._has_pending_turn_in(steps):
                        rew = self._extract_reward_from_text(joined_get, quest.get("rewards_text"))
                        self._complete_quest(quest, rewards_text=rew)
                        return {"executed": True, "quest": qname, "completed": True, "rewards": rew}
                elif not target_mob:
                    alt = self.get_next_eligible_quest(st)
                    return {
                        "executed": False,
                        "quest": qname,
                        "reason": err_get,
                        "fallback_quest": alt["name"] if alt and alt["name"] != qname else None,
                    }

        # Slay target mob (kill_mob / kill_n_mobs) via full CombatEngine + SkillsManager + BossEngine loop
        if target_mob:
            c_res = await self._execute_quest_combat(
                quest,
                target_mob,
                cur_key=cur_key,
                combat=combat,
                skills=skills,
                bosses=bosses,
            )
            if not c_res.get("ok"):
                alt = self.get_next_eligible_quest(st)
                out_fail: dict[str, Any] = {
                    "executed": False,
                    "quest": qname,
                    "reason": c_res.get("reason"),
                    "fallback_quest": alt["name"] if alt and alt["name"] != qname else None,
                }
                if "readiness" in c_res:
                    out_fail["readiness"] = c_res["readiness"]
                return out_fail

            if c_res.get("outcome") in ("fled", "recalled_instead_of_flee", "death"):
                return {
                    "executed": True,
                    "quest": qname,
                    "completed": False,
                    "combat_outcome": c_res.get("outcome"),
                    "command": c_res.get("command"),
                }

            joined_k = c_res.get("joined") or ""
            m_prog = QUEST_PROGRESS_RE.search(joined_k)
            if m_prog:
                progress_count = int(m_prog.group(1))
                target_count = int(m_prog.group(2))
            elif c_res.get("killed") or f"{target_mob.lower()} is dead" in joined_k.lower() or "dead!!" in joined_k.lower():
                progress_count += 1

            req["progress_count"] = progress_count
            req["target_count"] = target_count
            self.db.update_quest_status(qname, "in_progress", requirements=req)

            if self._is_authoritative_completion_text(joined_k) and not self._has_pending_turn_in(steps):
                rew = self._extract_reward_from_text(joined_k, quest.get("rewards_text")) or "quest_target_slain"
                self._complete_quest(quest, rewards_text=rew)
                return {
                    "executed": True,
                    "quest": qname,
                    "completed": True,
                    "progress": progress_count,
                    "target_count": target_count,
                    "rewards": rew,
                    "command": c_res.get("command"),
                    "commands": c_res.get("commands"),
                }
            if (
                (c_res.get("killed") or "dead!!" in joined_k.lower() or f"{target_mob.lower()} is dead" in joined_k.lower())
                and progress_count >= target_count
            ):
                if self._has_pending_turn_in(steps):
                    nxt = self._mark_steps_done_before_turn_in(qname, steps, requirements=req)
                    return {
                        "executed": True,
                        "quest": qname,
                        "completed": False,
                        "progress": progress_count,
                        "target_count": target_count,
                        "next_step": "turn_in",
                        "current_step_index": nxt,
                        "command": c_res.get("command"),
                        "commands": c_res.get("commands"),
                    }
                rew = self._extract_reward_from_text(joined_k, quest.get("rewards_text")) or "quest_target_slain"
                self._complete_quest(quest, rewards_text=rew)
                return {
                    "executed": True,
                    "quest": qname,
                    "completed": True,
                    "progress": progress_count,
                    "target_count": target_count,
                    "rewards": rew,
                    "command": c_res.get("command"),
                    "commands": c_res.get("commands"),
                }
            return {
                "executed": True,
                "quest": qname,
                "completed": False,
                "progress": progress_count,
                "target_count": target_count,
                "command": c_res.get("command"),
                "commands": c_res.get("commands"),
            }

        # Unsolvable step with no actionable command -> mark needs_review and move on
        self.db.mark_quest_needs_review(qname, "no_actionable_step")
        return {"executed": False, "quest": qname, "needs_review": True, "reason": "no_actionable_step"}
