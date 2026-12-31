"""SQLite persistence layer for dod_master.db (Python 3.10+ stdlib only).

Includes all tables for:
- Logging & Safety: raw_logs, unknown_lines, command_log, bot_kv, character_state
- Survival: food_items (seeded + auto-learned)
- Crawlers: help_topics, skills, class_crawl_status, crawl_coverage, command_captures,
  areas, deities, quests, clans, socials_headers, race_class_allowed, alignment_rules
- World Mapper: rooms, room_exits, secret_discoveries
- Catalogue (Part B): mobs, mob_xp_baselines, kill_history, mob_spawns, items,
  item_stats, mob_drops, shops, shop_items
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional

from dod_bot_pkg.parser import is_non_mob_entity

UNKNOWN_LINES_MAX_PATTERNS = 5000
_ANSI_STRIP_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07]*\x07")
_UTC_EPOCH_FLOOR: float = 1_000_000_000.0
_FAKE_UTC_OFFSET: float = 1_700_000_000.0

_MOB_PRESENCE_SUFFIX_RE = re.compile(
    r"\s+(?:is\s+sneaking\s+around\s+here|is\s+standing\s+here|is\s+resting\s+here|"
    r"is\s+sleeping\s+here|is\s+sitting\s+here|is\s+waiting\s+here|waits\s+here|"
    r"is\s+hovering\s+here|stands\s+proudly\s+before\s+you|"
    r"is\s+ready\s+to\s+attack|is\s+forging\s+weapons(?:\s+and\s+armor)?|"
    r"wanders\s+around\s+here|hops\s+around\s+here|floats\s+here|"
    r"hovers\s+here|stands\s+here|is\s+here(?:\s+forging\s+weapons)?)\b.*$",
    re.IGNORECASE,
)
_MOB_LEADING_TAGS_RE = re.compile(r"^(?:\([^)]+\)\s*|\d+\.\s*)+")
_MOB_TRAILING_STATE_RE = re.compile(r"(?:\s*(?:\[[^\]]+\]|\([^)]+\)))+$")
_MOB_ARTICLE_PREFIX_RE = re.compile(r"^(?:a|an|the|some)\s+", re.IGNORECASE)
_MOB_STOPWORDS = frozenset({"a", "an", "the", "some", "of", "in", "on", "at", "with", "mob", "unknown"})
_OUTCOME_CANON_MAP: dict[str, str] = {
    "victory": "victory",
    "win": "victory",
    "won": "victory",
    "flee": "flee",
    "fled": "flee",
    "recalled": "flee",
    "loss": "flee",
    "death": "death",
    "died": "death",
    "killed": "death",
    "interrupted": "interrupted",
    "disconnected": "interrupted",
    "botstop": "interrupted",
    "superseded": "interrupted",
    "unknown": "unknown",
}

KNOWN_MUD_CLASSES: frozenset[str] = frozenset(
    {
        "mage",
        "cleric",
        "thief",
        "warrior",
        "vampire",
        "druid",
        "ranger",
        "augurer",
        "paladin",
        "nephandi",
        "demon",
        "barbarian",
        "necromancer",
        "psionicist",
        "knight",
        "assassin",
    }
)


def split_class_names(class_name: Optional[str]) -> list[str]:
    """Split single or multi-class strings (e.g. 'Warrior/Mage', 'Ranger Cleric') safely."""
    raw = str(class_name or "").strip()
    if not raw:
        return []
    parts: list[str] = []
    seen_low: set[str] = set()
    # Explicit delimiters first: '/', ',', '+', '&', '|'
    delim_chunks = [c.strip() for c in re.split(r"[/,+&|]+", raw) if c.strip()]
    for chunk in delim_chunks:
        words = [w.strip() for w in chunk.split() if w.strip()]
        if len(words) > 1 and all(w.lower() in KNOWN_MUD_CLASSES for w in words):
            for w in words:
                wl = w.lower()
                if wl not in seen_low:
                    seen_low.add(wl)
                    parts.append(w)
        else:
            cl = chunk.lower()
            if cl not in seen_low:
                seen_low.add(cl)
                parts.append(chunk)
    return parts


def normalize_unknown_line(text: str) -> str:
    clean = _ANSI_STRIP_RE.sub("", text).replace("\r", "")
    return re.sub(r"\s+", " ", clean.strip().lower())


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def utc_iso_from_epoch(epoch_ts: float) -> str:
    return datetime.fromtimestamp(float(epoch_ts), tz=timezone.utc).isoformat()


def parse_utc_iso_any(raw: Any) -> Optional[float]:
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        txt = raw.strip()
        if txt.endswith("Z"):
            txt = txt[:-1] + "+00:00"
        dt = datetime.fromisoformat(txt)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        ts = dt.timestamp()
        return ts if math.isfinite(ts) else None
    except Exception:
        return None


def parse_utc_iso_epoch(raw: Any) -> Optional[float]:
    ts = parse_utc_iso_any(raw)
    return ts if (ts is not None and ts >= _UTC_EPOCH_FLOOR) else None


def valid_utc_epoch(val: Any) -> Optional[float]:
    if val is None or isinstance(val, bool):
        return None
    try:
        f = float(val)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(f) or f < _UTC_EPOCH_FLOOR:
        return None
    return f


def clean_mob_presence_name(raw_name: Optional[str]) -> str:
    """Strip ANSI, aura tags, and room presence suffixes while preserving articles."""
    plain = _ANSI_STRIP_RE.sub("", str(raw_name or "")).strip()
    if not plain:
        return ""
    plain = _MOB_LEADING_TAGS_RE.sub("", plain).strip()
    plain = _MOB_PRESENCE_SUFFIX_RE.sub("", plain).strip(" .")
    return plain


def normalize_mob_identity(raw_name: Optional[str]) -> tuple[str, bool, list[str]]:
    """Return (normalized_mob_name, is_partial_identity, keywords).

    Conservative normalization: strips ANSI, aura/state tags, numeric queue prefixes,
    presence suffixes, and leading articles (`a/an/the/some`) without blindly collapsing
    distinct multi-word mobs together. Marks bare generic or unconfirmed identities partial.
    """
    plain = _ANSI_STRIP_RE.sub("", str(raw_name or "")).strip()
    if not plain:
        return "unknown mob", True, []
    plain = _MOB_LEADING_TAGS_RE.sub("", plain).strip()
    plain = _MOB_PRESENCE_SUFFIX_RE.sub("", plain).strip()
    plain = _MOB_TRAILING_STATE_RE.sub("", plain).strip()
    plain = plain.strip(" .!?,;:\"'")
    while True:
        stripped_art = _MOB_ARTICLE_PREFIX_RE.sub("", plain).strip()
        if stripped_art == plain:
            break
        plain = stripped_art
    norm = re.sub(r"\s+", " ", plain.lower()).strip()
    if not norm:
        return "unknown mob", True, []
    tokens = [
        t.strip(".,!?:;'\"()")
        for t in norm.split()
        if t.strip(".,!?:;'\"()") and t.strip(".,!?:;'\"()") not in _MOB_STOPWORDS
    ]
    is_partial = norm in ("unknown mob", "mob", "unknown", "target") or len(tokens) == 0
    return norm, is_partial, tokens


def compute_level_band(player_level: Optional[int]) -> str:
    if player_level is None:
        return "unknown"
    try:
        lvl = int(player_level)
    except (TypeError, ValueError):
        return "unknown"
    if lvl <= 0:
        return "unknown"
    if lvl > 100:
        return "L101+"
    lo = ((lvl - 1) // 5) * 5 + 1
    hi = lo + 4
    return f"L{lo:02d}-{hi:02d}"


def compute_gear_band(gear_score: Optional[float]) -> str:
    if gear_score is None:
        return "unknown"
    try:
        gs = float(gear_score)
    except (TypeError, ValueError):
        return "unknown"
    if not math.isfinite(gs):
        return "unknown"
    if gs < 10.0:
        return "G0:minimal"
    if gs < 30.0:
        return "G1:starter"
    if gs < 60.0:
        return "G2:basic"
    if gs < 100.0:
        return "G3:solid"
    if gs < 150.0:
        return "G4:strong"
    return "G5:endgame"


def normalize_encounter_outcome(outcome: Optional[str]) -> str:
    low = str(outcome or "").strip().lower()
    return _OUTCOME_CANON_MAP.get(low, "unknown")


def encounter_comparability_weight(
    enc_level: Optional[int],
    enc_gear_score: Optional[float],
    cur_level: Optional[int],
    cur_gear_score: Optional[float],
) -> tuple[float, bool]:
    """Compute comparability weight in [0, 1] and whether encounter is stale lower-power."""
    w_lvl = 1.0
    if cur_level is not None and int(cur_level) > 0:
        c_lvl = int(cur_level)
        if enc_level is not None and int(enc_level) > 0:
            e_lvl = int(enc_level)
            if e_lvl <= c_lvl - 6:
                return 0.0, True
            if e_lvl <= c_lvl - 3:
                w_lvl = 0.55
            else:
                w_lvl = 1.0
        else:
            # Unknown historical level when current level is substantially higher -> downweight
            w_lvl = 0.45 if c_lvl >= 10 else 0.85

    w_gear = 1.0
    if cur_gear_score is not None and math.isfinite(float(cur_gear_score)):
        c_gs = float(cur_gear_score)
        if enc_gear_score is not None and math.isfinite(float(enc_gear_score)):
            e_gs = float(enc_gear_score)
            gap = c_gs - e_gs
            if gap >= max(20.0, 0.45 * c_gs):
                return 0.0, True
            if gap >= 12.0:
                w_gear = 0.55
            else:
                w_gear = 1.0
        else:
            w_gear = 0.75

    return round(w_lvl * w_gear, 4), False


EXIT_FAILURE_CATEGORIES: tuple[str, ...] = (
    "permanent_blocked",
    "closed_door",
    "locked_door",
    "missing_key_or_item",
    "conditional_restriction",
    "temporary_failure",
    "unknown_failure",
)

_EXIT_KEY_WORD_RE = re.compile(
    r"\b(?:key|keys|keycard|keyring|lockpick|pick|pass|passport|permit|ticket|token|"
    r"badge|seal|crest|emblem|sigil|medallion|amulet|talisman|ring|charm|stone|gem|"
    r"boat|raft|canoe|skiff|ferry|oar|torch|lantern|rope|ladder)\b",
    re.IGNORECASE,
)
_EXIT_STOPWORDS = frozenset({"a", "an", "the", "of", "in", "on", "to", "for", "with", "my", "your", "that", "this"})
_EXIT_PROMPT_OR_EXITS_RE = re.compile(
    r"^(?:\[?\s*Exits:\s*.*?\]?|.*Room:\s*<#?\d+>.*)$", re.IGNORECASE
)


def _extract_item_tokens(text: str) -> list[str]:
    clean = re.sub(r"[^a-z0-9'\s-]", " ", str(text or "").lower())
    out: list[str] = []
    for tok in clean.split():
        t = tok.strip("'-")
        if t and t not in _EXIT_STOPWORDS and len(t) >= 2 and t not in out:
            out.append(t)
    return out


def classify_exit_failure(
    lines_or_text: str | list[str],
    *,
    fallback_outcome: Optional[str] = None,
) -> dict[str, Any]:
    """Classify an exit movement refusal conservatively.

    Distinguishes 7 categories and NEVER marks an ambiguous or unknown failure
    as `permanent_blocked`.
    """
    if isinstance(lines_or_text, list):
        clean_lines: list[str] = []
        non_meta_lines: list[str] = []
        for raw in lines_or_text:
            plain = _ANSI_STRIP_RE.sub("", str(raw or "")).strip()
            if not plain:
                continue
            clean_lines.append(plain)
            if not _EXIT_PROMPT_OR_EXITS_RE.match(plain):
                non_meta_lines.append(plain)
        chosen = non_meta_lines or clean_lines
        evidence = " ".join(chosen).strip()
    else:
        evidence = _ANSI_STRIP_RE.sub("", str(lines_or_text or "")).strip()

    evidence_excerpt = re.sub(r"\s+", " ", evidence)[:300]
    low = evidence_excerpt.lower()
    low_sp = low.replace("_", " ")

    # 1. Temporary movement failures (never permanent)
    if any(p in low_sp for p in (
        "too exhausted",
        "don't have enough movement",
        "do not have enough movement",
        "not enough movement",
        "too tired",
    )):
        return {
            "category": "temporary_failure",
            "reason": "exhausted",
            "evidence": evidence_excerpt or "exhausted",
            "is_permanent": False,
            "is_closed": False,
            "is_locked": False,
            "required_condition": {"kind": "vitals", "need": "mv"},
            "default_cooldown_sec": 30.0,
        }
    if any(p in low_sp for p in (
        "you must be standing",
        "must be standing",
        "feel too relaxed",
        "too relaxed",
        "better stand up",
        "in your dreams",
        "while sleeping",
        "while sitting",
        "while resting",
    )):
        return {
            "category": "temporary_failure",
            "reason": "not_standing",
            "evidence": evidence_excerpt or "not_standing",
            "is_permanent": False,
            "is_closed": False,
            "is_locked": False,
            "required_condition": {"kind": "position", "need": "standing"},
            "default_cooldown_sec": 30.0,
        }
    if any(p in low_sp for p in (
        "no way! you are fighting",
        "you are fighting",
        "while in combat",
        "in the middle of fighting",
    )):
        return {
            "category": "temporary_failure",
            "reason": "in_combat",
            "evidence": evidence_excerpt or "in_combat",
            "is_permanent": False,
            "is_closed": False,
            "is_locked": False,
            "required_condition": {"kind": "combat", "need": "ooc"},
            "default_cooldown_sec": 15.0,
        }
    if any(p in low_sp for p in (
        "lost your concentration",
        "wait state",
        "wait a moment",
        "still recovering",
        "off balance",
        "too dizzy",
        "you are stunned",
        "immobilized",
        "held fast",
        "paralyzed",
    )):
        return {
            "category": "temporary_failure",
            "reason": "wait_or_stunned",
            "evidence": evidence_excerpt or "wait_or_stunned",
            "is_permanent": False,
            "is_closed": False,
            "is_locked": False,
            "required_condition": {"kind": "recovery", "need": "wait"},
            "default_cooldown_sec": 15.0,
        }
    if any(p in low_sp for p in (
        "lose your grip",
        "you slip",
        "too steep to climb",
        "fail to climb",
        "failed to climb",
        "can't climb",
        "cannot climb",
        "slip and fall",
    )):
        return {
            "category": "temporary_failure",
            "reason": "climb_slip",
            "evidence": evidence_excerpt or "climb_slip",
            "is_permanent": False,
            "is_closed": False,
            "is_locked": False,
            "required_condition": {"kind": "ability", "ability_hint": "fly", "need": "climb_or_fly"},
            "default_cooldown_sec": 20.0,
        }

    # 2. Locked doors (extract optional key hint if named alongside lock text)
    if any(p in low_sp for p in (
        "is locked",
        "it's locked",
        "door is locked",
        "gate is locked",
        "appears to be locked",
        "firmly locked",
        "locked no key",
        "locked door",
        "locked gate",
        "locked hatch",
        "locked portal",
        "doesn't fit the lock",
        "does not fit the lock",
        "you lack the key to unlock",
    )) or re.search(r"\blocked\b", low_sp) is not None:
        item_hint: Optional[str] = None
        m_key = re.search(
            r"\b(?:need|lack|require|requires|without|don't have|do not have)\s+(?:the|a|an)?\s*([a-z][a-z0-9' -]{1,40}?\bkey)\b",
            low_sp,
        )
        if m_key:
            item_hint = re.sub(r"^(?:a|an|the)\s+", "", m_key.group(1).strip())
        door_name: Optional[str] = None
        m_door = re.search(r"\bthe\s+([a-z][a-z0-9' -]{1,35}?\b(?:door|gate|hatch|grate|portal|portcullis|barricade))\b", low_sp)
        if m_door:
            door_name = m_door.group(1).strip()
        cond: dict[str, Any] = {"kind": "lock"}
        if item_hint:
            cond["kind"] = "item"
            cond["item_hint"] = item_hint
            cond["tokens"] = _extract_item_tokens(item_hint)
        reason = "locked_no_key" if "locked no key" in low_sp else "is_locked"
        return {
            "category": "locked_door",
            "reason": reason,
            "evidence": evidence_excerpt or "locked",
            "is_permanent": False,
            "is_closed": True,
            "is_locked": True,
            "door_name": door_name,
            "required_condition": cond,
            "default_cooldown_sec": 3600.0,
        }

    # 3. Temporal / shop hours check before generic "is closed"
    if (
        "is closed" in low_sp
        and any(tok in low_sp for tok in ("shop", "store", "for the night", "until dawn", "at night", "daytime", "open tomorrow"))
    ):
        return {
            "category": "conditional_restriction",
            "reason": "closed_hours",
            "evidence": evidence_excerpt or "closed_hours",
            "is_permanent": False,
            "is_closed": True,
            "is_locked": False,
            "required_condition": {"kind": "time", "hint": evidence_excerpt[:100]},
            "default_cooldown_sec": 300.0,
        }

    # 4. Closed doors (openable, non-locked)
    if (
        "locked" not in low_sp
        and any(p in low_sp for p in (
            "is closed",
            "it's closed",
            "door is closed",
            "gate is closed",
            "portcullis is closed",
            "hatch is closed",
            "appears to be closed",
            "closed door",
        ))
    ):
        door_name = None
        m_door = re.search(r"\bthe\s+([a-z][a-z0-9' -]{1,35}?\b(?:door|gate|hatch|grate|portal|portcullis|barricade))\b", low_sp)
        if m_door:
            door_name = m_door.group(1).strip()
        return {
            "category": "closed_door",
            "reason": "door_closed",
            "evidence": evidence_excerpt or "closed",
            "is_permanent": False,
            "is_closed": True,
            "is_locked": False,
            "door_name": door_name,
            "required_condition": {"kind": "door"},
            "default_cooldown_sec": 0.0,
        }

    # 5. Conditional restrictions (level, quest, alignment, class/order, abilities)
    m_lvl = re.search(
        r"(?:\bat\s+least\s+level|requires?\s+level|minimum\s+level|must\s+be\s+level|above\s+level|only\s+levels?)\s*(\d+)\b"
        r"|\blevels?\s*(\d+)\s*(?:\+|or\s+higher|and\s+above|or\s+above)\b",
        low_sp,
    )
    if m_lvl or any(p in low_sp for p in (
        "too low level",
        "not experienced enough",
        "insufficient level",
        "must gain more experience",
        "more experienced",
        "not ready to go",
    )):
        lvl_str = (m_lvl.group(1) or m_lvl.group(2)) if m_lvl else None
        min_level = int(lvl_str) if lvl_str else None
        reason = f"min_level_{min_level}" if min_level is not None else "level_restriction"
        return {
            "category": "conditional_restriction",
            "reason": reason,
            "evidence": evidence_excerpt or reason,
            "is_permanent": False,
            "is_closed": False,
            "is_locked": False,
            "required_condition": {"kind": "level", "min_level": min_level},
            "default_cooldown_sec": 3600.0,
        }

    if any(p in low_sp for p in (
        "must be flying",
        "need to fly",
        "cannot fly",
        "can't fly",
        "only those who fly",
        "must levitate",
        "cannot swim",
        "can't swim",
        "need to swim",
        "breathe underwater",
        "water breathing",
    )):
        ability_hint = "fly" if any(t in low_sp for t in ("fly", "levitate")) else "swim"
        return {
            "category": "conditional_restriction",
            "reason": f"ability_{ability_hint}",
            "evidence": evidence_excerpt or ability_hint,
            "is_permanent": False,
            "is_closed": False,
            "is_locked": False,
            "required_condition": {"kind": "ability", "ability_hint": ability_hint},
            "default_cooldown_sec": 3600.0,
        }

    if any(p in low_sp for p in (
        "your alignment",
        "not good enough",
        "not evil enough",
        "not pure enough",
        "must be good",
        "must be evil",
        "must be neutral",
        "too evil",
        "too good",
        "only the pure",
        "only the righteous",
        "only the wicked",
    )):
        align_req: Optional[str] = None
        if any(t in low_sp for t in ("must be good", "too evil", "not good enough", "not pure enough", "only the pure", "only the righteous")):
            align_req = "good"
        elif any(t in low_sp for t in ("must be evil", "too good", "only the wicked")):
            align_req = "evil"
        elif "must be neutral" in low_sp:
            align_req = "neutral"
        return {
            "category": "conditional_restriction",
            "reason": f"alignment_{align_req}" if align_req else "alignment_restriction",
            "evidence": evidence_excerpt or "alignment_restriction",
            "is_permanent": False,
            "is_closed": False,
            "is_locked": False,
            "required_condition": {"kind": "alignment", "align_req": align_req},
            "default_cooldown_sec": 3600.0,
        }

    if (
        re.search(r"\b(?:complete|finish|clear|undertake|accept)\b.*\bquest\b", low_sp)
        or re.search(r"\bquest\b.*\b(?:first|before|required)\b", low_sp)
        or any(p in low_sp for p in (
            "haven't earned",
            "have not earned",
            "not proven yourself",
            "not proved yourself",
            "prove your worth",
            "not worthy",
            "warden forbids",
            "guard refuses",
            "guard bars",
            "forbidden until",
            "seal remains unbroken",
            "until you have completed",
        ))
    ):
        return {
            "category": "conditional_restriction",
            "reason": "quest_restriction",
            "evidence": evidence_excerpt or "quest_restriction",
            "is_permanent": False,
            "is_closed": False,
            "is_locked": False,
            "required_condition": {"kind": "quest", "quest_hint": evidence_excerpt[:120]},
            "default_cooldown_sec": 3600.0,
        }

    if (
        any(p in low_sp for p in (
            "only members",
            "members only",
            "guild members only",
            "order members only",
            "are not allowed",
            "your class",
            "your race",
            "not of the order",
            "not initiated",
        ))
        or re.search(
            r"\bonly\s+(?:warriors|mages|clerics|thieves|vampires|demons|rangers|paladins|necromancers|monks|bards|order members)\b",
            low_sp,
        )
    ):
        return {
            "category": "conditional_restriction",
            "reason": "class_or_order_restriction",
            "evidence": evidence_excerpt or "class_or_order_restriction",
            "is_permanent": False,
            "is_closed": False,
            "is_locked": False,
            "required_condition": {"kind": "class_or_order", "hint": evidence_excerpt[:120]},
            "default_cooldown_sec": 3600.0,
        }

    # 6. Missing key or required item
    m_item = re.search(
        r"\b(?:you\s+)?(?:need|require|requires|lack|must\s+have|must\s+carry|don't\s+have|do\s+not\s+have|missing)\s+(?:a|an|the)?\s*([a-z][a-z0-9' -]{1,45}?)(?=\s+(?:to\s+(?:go|pass|enter|cross|open|unlock|traverse|board|sail|reach)|here|there|first|before)\b|[.!?,;\n]|$)",
        low_sp,
    )
    if not m_item:
        m_item = re.search(
            r"\bwithout\s+(?:a|an|the)?\s*([a-z][a-z0-9' -]{1,45}?)(?=\s+(?:to\s+(?:go|pass|enter|cross)|you\s+(?:can't|cannot)|first)\b|[.!?,;\n]|$)",
            low_sp,
        )
    if m_item:
        cand_item = re.sub(r"^(?:a|an|the)\s+", "", m_item.group(1).strip(" .!?,;:'\""))
        # Guard against infinitive phrases like "need to rest" or "need to be"
        if cand_item and not cand_item.startswith(("to ", "be ", "more ")):
            tokens = _extract_item_tokens(cand_item)
            reason = "need_a_boat" if cand_item == "boat" else f"missing_{cand_item.replace(' ', '_')}"[:64]
            return {
                "category": "missing_key_or_item",
                "reason": reason,
                "evidence": evidence_excerpt or reason,
                "is_permanent": False,
                "is_closed": False,
                "is_locked": False,
                "required_condition": {
                    "kind": "item",
                    "item_hint": cand_item,
                    "tokens": tokens,
                },
                "default_cooldown_sec": 3600.0,
            }

    # 7. Confirmed permanent wall / nonexistent exit (explicit unambiguous phrasing ONLY)
    if any(p in low_sp for p in (
        "alas, you cannot go that way",
        "you cannot go that way",
        "cannot go that way",
        "there is no exit in that direction",
        "no exit in that direction",
        "no exit that way",
        "there is nothing in that direction",
        "way is permanently blocked",
        "way is permanently sealed",
        "solid stone wall blocks",
        "solid rock wall blocks",
        "impassable wall",
        "seems to be quite impenetrable",
        "collapsed and impassable",
    )):
        return {
            "category": "permanent_blocked",
            "reason": "cannot_go_that_way",
            "evidence": evidence_excerpt or "cannot_go_that_way",
            "is_permanent": True,
            "is_closed": False,
            "is_locked": False,
            "required_condition": {},
            "default_cooldown_sec": 0.0,
        }

    # 8. Unknown / ambiguous failure (NEVER marked permanent from ambiguity)
    fallback_reason = (fallback_outcome or "").strip() or (
        re.sub(r"[^a-z0-9_]+", "_", low_sp).strip("_")[:48] or "unknown_failure"
    )
    if fallback_reason in ("refused_move", ""):
        fallback_reason = "unknown_failure"
    return {
        "category": "unknown_failure",
        "reason": fallback_reason,
        "evidence": evidence_excerpt or fallback_reason,
        "is_permanent": False,
        "is_closed": False,
        "is_locked": False,
        "required_condition": {},
        "default_cooldown_sec": 300.0,
    }


SEED_FOOD_ITEMS: tuple[tuple[str, str, str], ...] = (
    ("pickled herring", "herring", "seed"),
    ("good berry", "berry", "seed"),
    ("piece of haggis", "haggis", "seed"),
    ("venison steak", "steak", "seed"),
    ("slice of wayfarer's bread", "bread", "seed"),
    ("apple", "apple", "seed"),
    ("pear", "pear", "seed"),
    ("fig", "fig", "seed"),
    ("delicious fig", "fig", "seed"),
    ("honeycomb", "honeycomb", "seed"),
    ("magic mushroom", "mushroom", "seed"),
    ("burnt heart", "heart", "empirical"),
)


SCHEMA_SQL = """
PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS raw_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    raw_ansi TEXT NOT NULL,
    plain_text TEXT NOT NULL,
    is_prompt INTEGER NOT NULL DEFAULT 0,
    parsed_kind TEXT
);

CREATE TABLE IF NOT EXISTS unknown_lines (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    raw_ansi TEXT NOT NULL,
    plain_text TEXT NOT NULL,
    norm_text TEXT,
    seen_count INTEGER NOT NULL DEFAULT 1,
    first_seen TEXT,
    last_seen TEXT,
    context_mode TEXT NOT NULL,
    room_vnum INTEGER,
    in_combat INTEGER NOT NULL DEFAULT 0,
    resolved INTEGER NOT NULL DEFAULT 0,
    resolution_note TEXT
);

CREATE TABLE IF NOT EXISTS command_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    command TEXT NOT NULL,
    fingerprint_json TEXT NOT NULL,
    outcome TEXT NOT NULL,
    response_excerpt TEXT,
    cooldown_seconds REAL NOT NULL DEFAULT 0,
    error_detail TEXT
);

CREATE TABLE IF NOT EXISTS food_items (
    name TEXT PRIMARY KEY,
    eat_keyword TEXT NOT NULL,
    source TEXT NOT NULL,
    added_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS rooms (
    room_key TEXT PRIMARY KEY,
    vnum INTEGER NOT NULL,
    title TEXT NOT NULL,
    area TEXT NOT NULL,
    description TEXT,
    exits_raw TEXT,
    sector TEXT,
    items_seen_json TEXT NOT NULL DEFAULT '[]',
    mobs_seen_json TEXT NOT NULL DEFAULT '[]',
    raw_ansi_look TEXT,
    flags TEXT,
    dangerous INTEGER NOT NULL DEFAULT 0,
    danger_reason TEXT,
    aggro_on_entry INTEGER NOT NULL DEFAULT 0,
    aggro_mob_name TEXT,
    aggro_mob_level INTEGER,
    is_quest_hub INTEGER NOT NULL DEFAULT 0,
    is_synthetic_vnum INTEGER NOT NULL DEFAULT 0,
    visited INTEGER NOT NULL DEFAULT 0,
    first_seen TEXT NOT NULL,
    last_seen TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_rooms_vnum ON rooms(vnum);

CREATE TABLE IF NOT EXISTS room_exits (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    from_room_key TEXT NOT NULL,
    direction TEXT NOT NULL,
    to_room_key TEXT,
    to_vnum INTEGER,
    door_name TEXT,
    is_closed INTEGER NOT NULL DEFAULT 0,
    is_locked INTEGER NOT NULL DEFAULT 0,
    key_used TEXT,
    is_secret INTEGER NOT NULL DEFAULT 0,
    discover_command TEXT,
    verified INTEGER NOT NULL DEFAULT 0,
    blocked_reason TEXT,
    failure_category TEXT,
    failure_reason TEXT,
    failure_evidence TEXT,
    failure_ts_utc REAL,
    failure_cooldown_until_utc REAL,
    failure_count INTEGER NOT NULL DEFAULT 0,
    is_permanent INTEGER NOT NULL DEFAULT 0,
    required_condition_json TEXT,
    failure_context_json TEXT,
    last_probe_ts_utc REAL,
    UNIQUE(from_room_key, direction),
    FOREIGN KEY(from_room_key) REFERENCES rooms(room_key)
);

CREATE TABLE IF NOT EXISTS secret_discoveries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    room_key TEXT NOT NULL,
    keyword_matched TEXT NOT NULL,
    command_used TEXT NOT NULL,
    result_plain TEXT NOT NULL,
    discovered_exit_dir TEXT,
    discovered_at TEXT NOT NULL,
    UNIQUE(room_key, keyword_matched, command_used)
);

CREATE TABLE IF NOT EXISTS help_topics (
    primary_keyword TEXT PRIMARY KEY,
    min_level INTEGER NOT NULL,
    aliases_json TEXT NOT NULL,
    keywords_raw TEXT NOT NULL,
    body_raw_ansi TEXT,
    body_plain TEXT,
    hlist_level_seen INTEGER,
    captured_at TEXT
);

CREATE TABLE IF NOT EXISTS skills (
    class TEXT NOT NULL,
    type TEXT NOT NULL,
    level INTEGER NOT NULL,
    name TEXT NOT NULL,
    adept_pct INTEGER NOT NULL,
    min_pos TEXT,
    required_style TEXT,
    updated_at TEXT NOT NULL,
    PRIMARY KEY(class, type, name)
);

CREATE TABLE IF NOT EXISTS class_crawl_status (
    class_name TEXT PRIMARY KEY,
    class_index INTEGER,
    status TEXT NOT NULL DEFAULT 'pending',
    refusal_message TEXT,
    attempts INTEGER NOT NULL DEFAULT 0,
    last_character_class TEXT,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS crawl_coverage (
    crawl_name TEXT PRIMARY KEY,
    max_level_covered INTEGER NOT NULL DEFAULT -1,
    status TEXT NOT NULL DEFAULT 'pending',
    last_run_at TEXT,
    notes TEXT
);

CREATE TABLE IF NOT EXISTS command_captures (
    command TEXT PRIMARY KEY,
    raw_ansi TEXT NOT NULL,
    plain_text TEXT NOT NULL,
    captured_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS command_registry (
    command_name TEXT PRIMARY KEY,
    category TEXT,
    min_level INTEGER,
    help_keyword TEXT,
    help_verified INTEGER NOT NULL DEFAULT 0,
    first_seen TEXT NOT NULL,
    last_seen TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS areas (
    name TEXT PRIMARY KEY,
    raw_line TEXT NOT NULL,
    level_range TEXT,
    avg_mob_level INTEGER,
    rec_min_level INTEGER,
    rec_max_level INTEGER,
    author TEXT,
    captured_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS deities (
    name TEXT PRIMARY KEY,
    raw_line TEXT NOT NULL,
    captured_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS quests (
    name TEXT PRIMARY KEY,
    raw_line TEXT NOT NULL,
    captured_at TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    objective_type TEXT,
    target_mob TEXT,
    target_item TEXT,
    target_area TEXT,
    requirements_json TEXT NOT NULL DEFAULT '{}',
    steps_json TEXT NOT NULL DEFAULT '[]',
    current_step_index INTEGER NOT NULL DEFAULT 0,
    rewards_text TEXT,
    min_level INTEGER,
    alignment_note TEXT,
    fail_count INTEGER NOT NULL DEFAULT 0,
    last_error TEXT,
    updated_at TEXT,
    raw_assignment_text TEXT,
    quest_type TEXT,
    source_type TEXT DEFAULT 'log',
    giver_room_key TEXT,
    needs_review INTEGER NOT NULL DEFAULT 0,
    review_reason TEXT,
    xp_gained INTEGER NOT NULL DEFAULT 0,
    qp_gained INTEGER NOT NULL DEFAULT 0,
    gold_gained INTEGER NOT NULL DEFAULT 0,
    completed_at TEXT,
    duration_sec REAL,
    time_remaining INTEGER,
    room_hint TEXT
);

CREATE TABLE IF NOT EXISTS clans (
    name TEXT PRIMARY KEY,
    raw_line TEXT NOT NULL,
    captured_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS socials_headers (
    social_name TEXT PRIMARY KEY,
    captured_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS race_class_allowed (
    race_name TEXT NOT NULL,
    class_name TEXT NOT NULL,
    allowed INTEGER,
    source_help_topic TEXT,
    updated_at TEXT NOT NULL,
    PRIMARY KEY(race_name, class_name)
);

CREATE TABLE IF NOT EXISTS alignment_rules (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    scope_type TEXT NOT NULL,
    scope_name TEXT NOT NULL,
    min_align INTEGER,
    max_align INTEGER,
    notes TEXT,
    source_help_topic TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(scope_type, scope_name)
);

CREATE TABLE IF NOT EXISTS character_state (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    char_name TEXT,
    race TEXT,
    class_name TEXT,
    level INTEGER,
    hp_cur INTEGER,
    hp_max INTEGER,
    resource_type TEXT,
    resource_cur INTEGER,
    resource_max INTEGER,
    mv_cur INTEGER,
    mv_max INTEGER,
    alignment INTEGER,
    xp_cur INTEGER,
    xp_needed INTEGER,
    time_of_day TEXT,
    in_combat INTEGER NOT NULL DEFAULT 0,
    opponent_condition TEXT,
    room_vnum INTEGER,
    room_title TEXT,
    room_area TEXT,
    room_key TEXT,
    inventory_count INTEGER NOT NULL DEFAULT 0,
    last_prompt TEXT NOT NULL DEFAULT '',
    prompt_original TEXT,
    fprompt_original TEXT,
    prompt_verified INTEGER NOT NULL DEFAULT 0,
    prompt_has_vnum INTEGER NOT NULL DEFAULT 0,
    combat_style TEXT,
    stealth_flags TEXT,
    alignment_label TEXT,
    strength INTEGER,
    dexterity INTEGER,
    constitution INTEGER,
    wisdom INTEGER,
    luck INTEGER,
    armor INTEGER,
    glory INTEGER NOT NULL DEFAULT 0,
    position TEXT,
    train_points INTEGER NOT NULL DEFAULT 0,
    mental_state INTEGER,
    updated_at TEXT NOT NULL
);

-- Part B Catalogue tables (mobs, mob_xp_baselines, kill_history + new items/item_stats/mob_drops/mob_spawns/shops/shop_items)
CREATE TABLE IF NOT EXISTS mobs (
    name TEXT PRIMARY KEY,
    aggro INTEGER NOT NULL DEFAULT 0,
    consider_text TEXT,
    mob_alignment TEXT,
    mob_level INTEGER,
    equipment_inspected INTEGER NOT NULL DEFAULT 0,
    first_seen TEXT NOT NULL,
    last_seen TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS mob_xp_baselines (
    mob_name TEXT PRIMARY KEY,
    avg_xp REAL NOT NULL,
    samples INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS kill_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    mob_name TEXT NOT NULL,
    room_key TEXT,
    room_vnum INTEGER,
    area TEXT,
    xp_gained INTEGER NOT NULL DEFAULT 0,
    time_to_kill_sec REAL,
    damage_taken INTEGER NOT NULL DEFAULT 0,
    mob_alignment TEXT
);

CREATE TABLE IF NOT EXISTS mob_spawns (
    mob_name TEXT NOT NULL,
    room_key TEXT NOT NULL,
    room_vnum INTEGER,
    area TEXT NOT NULL,
    seen_count INTEGER NOT NULL DEFAULT 1,
    last_seen TEXT NOT NULL,
    norm_mob_name TEXT,
    state TEXT NOT NULL DEFAULT 'observed_in_room',
    source TEXT,
    confidence REAL NOT NULL DEFAULT 0.5,
    absent_count INTEGER NOT NULL DEFAULT 0,
    kill_count INTEGER NOT NULL DEFAULT 0,
    first_seen TEXT,
    last_confirmed_sighting_ts REAL,
    last_confirmed_kill_ts REAL,
    last_absent_at_ts REAL,
    first_subsequent_respawn_ts REAL,
    observed_respawn_interval_sec REAL,
    respawn_sample_count INTEGER NOT NULL DEFAULT 0,
    respawn_confidence REAL NOT NULL DEFAULT 0.0,
    PRIMARY KEY(mob_name, room_key)
);

CREATE TABLE IF NOT EXISTS mob_areas (
    norm_mob_name TEXT NOT NULL,
    mob_name TEXT NOT NULL,
    area TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT 'where',
    confidence REAL NOT NULL DEFAULT 0.4,
    seen_count INTEGER NOT NULL DEFAULT 1,
    first_seen TEXT NOT NULL,
    last_seen TEXT NOT NULL,
    PRIMARY KEY(norm_mob_name, area)
);

CREATE TABLE IF NOT EXISTS items (
    item_key TEXT PRIMARY KEY, -- "{name}::{item_type}::{level}::{weight}"
    name TEXT NOT NULL,
    keywords TEXT NOT NULL,
    item_type TEXT,
    wear_location TEXT,
    special_properties TEXT,
    weight INTEGER,
    value INTEGER,
    level INTEGER,
    capacity TEXT,
    spells_line TEXT,
    raw_identify_text TEXT,
    unrecognized_lines_flagged INTEGER NOT NULL DEFAULT 0,
    origin_mob TEXT,
    origin_room_key TEXT,
    source TEXT,
    seen_char_class TEXT,
    seen_char_level INTEGER,
    needs_review INTEGER NOT NULL DEFAULT 0,
    review_reason TEXT,
    times_seen INTEGER NOT NULL DEFAULT 1,
    first_seen TEXT NOT NULL,
    last_seen TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS item_restrictions (
    item_key TEXT,
    item_name TEXT NOT NULL,
    class_name TEXT NOT NULL,
    reason TEXT NOT NULL,
    raw_line TEXT,
    created_at TEXT NOT NULL,
    PRIMARY KEY(item_name, class_name)
);

CREATE TABLE IF NOT EXISTS item_stats (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    item_key TEXT NOT NULL,
    stat_label TEXT NOT NULL,
    stat_value TEXT NOT NULL,
    UNIQUE(item_key, stat_label, stat_value),
    FOREIGN KEY(item_key) REFERENCES items(item_key)
);

CREATE TABLE IF NOT EXISTS mob_drops (
    mob_name TEXT NOT NULL,
    item_name TEXT NOT NULL,
    drop_count INTEGER NOT NULL DEFAULT 1,
    last_seen TEXT NOT NULL,
    PRIMARY KEY(mob_name, item_name)
);

CREATE TABLE IF NOT EXISTS shops (
    shop_key TEXT PRIMARY KEY, -- "{room_key}::{shopkeeper}"
    shopkeeper TEXT NOT NULL,
    room_key TEXT,
    room_vnum INTEGER,
    area TEXT,
    raw_list_text TEXT,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS shop_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    shop_key TEXT NOT NULL,
    item_name TEXT NOT NULL,
    price INTEGER NOT NULL,
    currency TEXT NOT NULL DEFAULT 'gold',
    level INTEGER,
    qty_text TEXT,
    raw_line TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(shop_key, item_name, price),
    FOREIGN KEY(shop_key) REFERENCES shops(shop_key)
);

CREATE TABLE IF NOT EXISTS combat_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    event_type TEXT NOT NULL,
    actor TEXT,
    target TEXT,
    verb TEXT,
    message_plain TEXT NOT NULL,
    room_vnum INTEGER
);

CREATE TABLE IF NOT EXISTS combat_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    mob_name TEXT NOT NULL,
    room_key TEXT,
    room_vnum INTEGER,
    area TEXT,
    actions_json TEXT NOT NULL,
    damage_dealt_events INTEGER NOT NULL DEFAULT 0,
    damage_taken INTEGER NOT NULL DEFAULT 0,
    resource_type TEXT,
    resource_used INTEGER NOT NULL DEFAULT 0,
    resource_gained INTEGER NOT NULL DEFAULT 0,
    time_to_kill_sec REAL NOT NULL DEFAULT 0.0,
    rounds INTEGER NOT NULL DEFAULT 0,
    xp_gained INTEGER NOT NULL DEFAULT 0,
    result TEXT NOT NULL,
    notes TEXT
);

CREATE TABLE IF NOT EXISTS variety_cycles (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    target_mob TEXT NOT NULL,
    baseline_xp REAL NOT NULL,
    trigger_xp INTEGER NOT NULL,
    mobs_killed_count INTEGER NOT NULL DEFAULT 0,
    easy_mobs_json TEXT NOT NULL DEFAULT '[]',
    post_test_xp INTEGER,
    xp_recovered INTEGER NOT NULL DEFAULT 0,
    notes TEXT
);

CREATE TABLE IF NOT EXISTS corpse_recovery_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    death_room_vnum INTEGER,
    death_room_key TEXT,
    recall_vnum INTEGER,
    method TEXT NOT NULL,
    path_steps INTEGER NOT NULL DEFAULT 0,
    elapsed_sec REAL NOT NULL DEFAULT 0.0,
    outcome TEXT NOT NULL,
    notes TEXT
);

CREATE TABLE IF NOT EXISTS class_refill_methods (
    class_name TEXT NOT NULL,
    command TEXT NOT NULL,
    resource_type TEXT NOT NULL DEFAULT 'bp',
    source TEXT NOT NULL,
    success_count INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL,
    PRIMARY KEY(class_name, command)
);

CREATE TABLE IF NOT EXISTS character_skills (
    char_name TEXT NOT NULL,
    class_name TEXT NOT NULL,
    skill_type TEXT NOT NULL,
    skill_name TEXT NOT NULL,
    unlocked_level INTEGER NOT NULL DEFAULT 0,
    current_pct INTEGER NOT NULL DEFAULT 0,
    adept_pct INTEGER NOT NULL DEFAULT 100,
    category TEXT NOT NULL DEFAULT 'utility',
    min_pos TEXT,
    required_style TEXT,
    trainer_capped INTEGER NOT NULL DEFAULT 0,
    trainer_cap_pct INTEGER,
    practice_verified INTEGER NOT NULL DEFAULT 0,
    last_practiced_at TEXT,
    last_verified_at TEXT,
    practice_failed_reason TEXT,
    deferred_until_utc REAL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY(char_name, class_name, skill_name)
);

CREATE TABLE IF NOT EXISTS skill_performance (
    class_name TEXT NOT NULL,
    skill_name TEXT NOT NULL,
    uses INTEGER NOT NULL DEFAULT 0,
    wins INTEGER NOT NULL DEFAULT 0,
    fails INTEGER NOT NULL DEFAULT 0,
    total_damage_events INTEGER NOT NULL DEFAULT 0,
    total_resource_used INTEGER NOT NULL DEFAULT 0,
    total_ttk_sec REAL NOT NULL DEFAULT 0.0,
    total_xp_gained INTEGER NOT NULL DEFAULT 0,
    waste_events INTEGER NOT NULL DEFAULT 0,
    priority_score REAL NOT NULL DEFAULT 1.0,
    updated_at TEXT NOT NULL,
    PRIMARY KEY(class_name, skill_name)
);

CREATE TABLE IF NOT EXISTS equipped_gear (
    slot TEXT PRIMARY KEY,
    item_key TEXT,
    item_name TEXT NOT NULL,
    keyword TEXT NOT NULL,
    score REAL NOT NULL DEFAULT 0.0,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS gear_want_list (
    item_name TEXT PRIMARY KEY,
    item_key TEXT,
    slot TEXT,
    score REAL NOT NULL DEFAULT 0.0,
    source_type TEXT NOT NULL,
    source_detail TEXT,
    priority_rank INTEGER NOT NULL DEFAULT 999,
    acquired INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS zone_metrics (
    area TEXT PRIMARY KEY,
    kills INTEGER NOT NULL DEFAULT 0,
    deaths INTEGER NOT NULL DEFAULT 0,
    total_xp INTEGER NOT NULL DEFAULT 0,
    total_time_sec REAL NOT NULL DEFAULT 0.0,
    total_resource_used INTEGER NOT NULL DEFAULT 0,
    waste_events INTEGER NOT NULL DEFAULT 0,
    xp_per_hour REAL NOT NULL DEFAULT 0.0,
    recent_xp_per_hour REAL NOT NULL DEFAULT 0.0,
    trend REAL NOT NULL DEFAULT 0.0,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS learning_snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    area TEXT,
    xp_per_hour REAL NOT NULL,
    deaths INTEGER NOT NULL,
    waste_events INTEGER NOT NULL,
    practice_pct_avg REAL NOT NULL,
    gear_score REAL NOT NULL,
    trend REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS quest_catalog (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    keyword TEXT UNIQUE NOT NULL,
    entry_type TEXT NOT NULL DEFAULT 'quest_guide',
    story_text TEXT NOT NULL DEFAULT '',
    suggested_level INTEGER,
    difficulty TEXT,
    quest_points_rating TEXT,
    mobiles_rating TEXT,
    puzzle_rating TEXT,
    puzzle_note TEXT,
    overall_rating TEXT,
    equipment_rating TEXT,
    equipment_note TEXT,
    extra_labels_json TEXT NOT NULL DEFAULT '{}',
    raw_text TEXT NOT NULL,
    puzzle_type TEXT NOT NULL DEFAULT 'none',
    puzzle_solvable INTEGER NOT NULL DEFAULT 1,
    linked_areas_json TEXT NOT NULL DEFAULT '[]',
    linked_rooms_json TEXT NOT NULL DEFAULT '[]',
    linked_mobs_json TEXT NOT NULL DEFAULT '[]',
    needs_review INTEGER NOT NULL DEFAULT 0,
    review_reason TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS rating_scale (
    rating_word TEXT PRIMARY KEY,
    numeric_rank INTEGER NOT NULL,
    categories_json TEXT NOT NULL DEFAULT '[]',
    occurrences INTEGER NOT NULL DEFAULT 1,
    is_known_order INTEGER NOT NULL DEFAULT 1,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS riddle_bank (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    text TEXT UNIQUE NOT NULL,
    normalized_text TEXT NOT NULL,
    answer TEXT,
    source TEXT,
    success_count INTEGER NOT NULL DEFAULT 0,
    failed_answers_json TEXT NOT NULL DEFAULT '[]',
    needs_review INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS quest_givers (
    room_key TEXT PRIMARY KEY,
    mob_name TEXT NOT NULL,
    area TEXT NOT NULL,
    trigger_text TEXT NOT NULL,
    requested_phrase TEXT,
    last_used TEXT,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS quest_completion_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    quest_name TEXT NOT NULL,
    area TEXT,
    xp_gained INTEGER NOT NULL DEFAULT 0,
    qp_gained INTEGER NOT NULL DEFAULT 0,
    gold_gained INTEGER NOT NULL DEFAULT 0,
    duration_sec REAL NOT NULL DEFAULT 1.0,
    rewards_text TEXT
);

CREATE TABLE IF NOT EXISTS quest_patterns (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    quest_type TEXT NOT NULL,
    pattern_regex TEXT NOT NULL,
    entity_groups_json TEXT NOT NULL DEFAULT '{}',
    source_help_keyword TEXT,
    status TEXT NOT NULL DEFAULT 'active',
    solved_count INTEGER NOT NULL DEFAULT 0,
    priority INTEGER NOT NULL DEFAULT 100,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(quest_type, pattern_regex)
);

CREATE TABLE IF NOT EXISTS quest_samples (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    sample_kind TEXT NOT NULL DEFAULT 'assignment',
    text TEXT UNIQUE NOT NULL,
    area TEXT,
    level INTEGER,
    outcome TEXT NOT NULL DEFAULT 'pending',
    matched_pattern_id INTEGER,
    proposed_pattern_id INTEGER,
    needs_review INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS perf_metrics (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    metric_type TEXT NOT NULL,
    duration_sec REAL NOT NULL,
    area TEXT,
    target TEXT,
    command TEXT,
    detail_json TEXT NOT NULL DEFAULT '{}'
);

CREATE INDEX IF NOT EXISTS idx_perf_metrics_type ON perf_metrics(metric_type);

CREATE TABLE IF NOT EXISTS regen_rooms (
    room_key TEXT PRIMARY KEY,
    area TEXT,
    room_title TEXT,
    resource_type TEXT NOT NULL DEFAULT 'mana',
    regen_multiplier REAL NOT NULL DEFAULT 1.5,
    observed_hp_rate REAL NOT NULL DEFAULT 0.0,
    observed_res_rate REAL NOT NULL DEFAULT 0.0,
    source TEXT NOT NULL DEFAULT 'help',
    notes TEXT,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS boss_fights (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    clock_ts REAL NOT NULL DEFAULT 0.0,
    mob_name TEXT NOT NULL,
    room_key TEXT,
    room_vnum INTEGER,
    area TEXT,
    mob_level INTEGER,
    round_damages_json TEXT NOT NULL DEFAULT '[]',
    max_burst INTEGER NOT NULL DEFAULT 0,
    avg_dpr REAL NOT NULL DEFAULT 0.0,
    special_attacks_json TEXT NOT NULL DEFAULT '[]',
    rounds INTEGER NOT NULL DEFAULT 0,
    outcome TEXT NOT NULL,
    loot_json TEXT NOT NULL DEFAULT '[]',
    consider_text TEXT,
    player_level INTEGER,
    player_max_hp INTEGER,
    gear_score REAL,
    notes TEXT
);

CREATE INDEX IF NOT EXISTS idx_boss_fights_mob ON boss_fights(mob_name);

CREATE TABLE IF NOT EXISTS mob_danger_stats (
    mob_name TEXT PRIMARY KEY,
    danger_score REAL NOT NULL DEFAULT 0.0,
    max_burst INTEGER NOT NULL DEFAULT 0,
    avg_dpr REAL NOT NULL DEFAULT 0.0,
    special_attacks_json TEXT NOT NULL DEFAULT '[]',
    deaths INTEGER NOT NULL DEFAULT 0,
    flees INTEGER NOT NULL DEFAULT 0,
    victories INTEGER NOT NULL DEFAULT 0,
    is_boss INTEGER NOT NULL DEFAULT 0,
    notes TEXT,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS mob_immunities (
    mob_name TEXT NOT NULL,
    damage_or_spell TEXT NOT NULL,
    effect_type TEXT NOT NULL DEFAULT 'immune',
    raw_line TEXT,
    hits INTEGER NOT NULL DEFAULT 1,
    first_seen TEXT NOT NULL,
    last_seen TEXT NOT NULL,
    PRIMARY KEY(mob_name, damage_or_spell)
);

CREATE TABLE IF NOT EXISTS consumables (
    item_key TEXT PRIMARY KEY,
    item_name TEXT NOT NULL,
    keyword TEXT NOT NULL,
    item_type TEXT NOT NULL,
    role TEXT NOT NULL,
    effects_json TEXT NOT NULL DEFAULT '[]',
    count INTEGER NOT NULL DEFAULT 1,
    identified INTEGER NOT NULL DEFAULT 0,
    raw_text TEXT,
    kind TEXT,
    effect_text TEXT,
    source_type TEXT,
    source_name TEXT,
    source_room_key TEXT,
    price INTEGER,
    uses INTEGER NOT NULL DEFAULT 1,
    item_level INTEGER,
    order_only INTEGER NOT NULL DEFAULT 0,
    needs_verification INTEGER NOT NULL DEFAULT 0,
    use_verb TEXT,
    requires_drop INTEGER NOT NULL DEFAULT 0,
    last_verified TEXT,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS scroll_requirements (
    item_key TEXT NOT NULL,
    item_name TEXT NOT NULL,
    character_name TEXT NOT NULL,
    min_int_seen INTEGER,
    result TEXT NOT NULL,
    raw_text TEXT,
    updated_at TEXT NOT NULL,
    PRIMARY KEY(item_key, character_name)
);

CREATE TABLE IF NOT EXISTS gear_wishlist (
    item_name TEXT PRIMARY KEY,
    item_key TEXT,
    slot TEXT NOT NULL,
    equipped_score REAL NOT NULL DEFAULT 0.0,
    candidate_score REAL NOT NULL DEFAULT 0.0,
    upgrade_value REAL NOT NULL DEFAULT 0.0,
    source_type TEXT NOT NULL,
    source_name TEXT,
    area TEXT,
    difficulty TEXT,
    drop_chance REAL,
    room_key TEXT,
    priority_rank INTEGER NOT NULL DEFAULT 999,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS level_xp_curve (
    level INTEGER PRIMARY KEY,
    xp_needed INTEGER NOT NULL,
    xp_cur_seen INTEGER,
    xp_gained_total INTEGER NOT NULL DEFAULT 0,
    observed_xp_per_hour REAL NOT NULL DEFAULT 0.0,
    est_time_to_level_sec REAL,
    best_zone TEXT,
    is_bottleneck INTEGER NOT NULL DEFAULT 0,
    notes TEXT,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS blood_stats (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    skill TEXT NOT NULL,
    mob TEXT NOT NULL,
    area TEXT,
    room_key TEXT,
    bp_before INTEGER,
    bp_after INTEGER,
    bp_gain INTEGER NOT NULL DEFAULT 0,
    hp_gain INTEGER NOT NULL DEFAULT 0,
    duration_sec REAL NOT NULL DEFAULT 0.0,
    incident_flag INTEGER NOT NULL DEFAULT 0,
    notes TEXT,
    time TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS bot_kv (
    key TEXT PRIMARY KEY,
    value_json TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS starter_guide (
    source TEXT PRIMARY KEY,
    raw_text TEXT NOT NULL,
    facts_json TEXT NOT NULL DEFAULT '{}',
    captured_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS starter_weapons (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    char_name TEXT,
    class_name TEXT NOT NULL,
    weapon_name TEXT NOT NULL,
    weapon_type TEXT,
    weapon_skill TEXT,
    reply_text TEXT NOT NULL,
    captured_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS identify_queue (
    item_key TEXT PRIMARY KEY,
    item_name TEXT NOT NULL,
    keyword TEXT NOT NULL,
    source TEXT,
    status TEXT NOT NULL DEFAULT 'pending',
    attempts INTEGER NOT NULL DEFAULT 0,
    queued_at TEXT NOT NULL,
    identified_at TEXT
);

CREATE TABLE IF NOT EXISTS bootstrap_steps (
    step_name TEXT PRIMARY KEY,
    status TEXT NOT NULL,
    reason TEXT,
    reply_text TEXT,
    detail_json TEXT NOT NULL DEFAULT '{}',
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS item_keep (
    item_name TEXT PRIMARY KEY,
    item_key TEXT,
    reason TEXT NOT NULL DEFAULT 'key',
    keyword TEXT,
    added_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS gear_sources (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_type TEXT NOT NULL,
    source_name TEXT NOT NULL,
    area TEXT,
    room_range TEXT,
    room_key TEXT,
    item_name TEXT NOT NULL,
    flags TEXT,
    verified INTEGER NOT NULL DEFAULT 0,
    notes TEXT,
    updated_at TEXT NOT NULL,
    UNIQUE(source_type, source_name, item_name)
);

CREATE TABLE IF NOT EXISTS cooking_sources (
    mob_name TEXT NOT NULL,
    body_part TEXT NOT NULL,
    area TEXT,
    room_key TEXT,
    count INTEGER NOT NULL DEFAULT 1,
    last_seen TEXT NOT NULL,
    PRIMARY KEY(mob_name, body_part)
);

CREATE TABLE IF NOT EXISTS mob_respawns (
    mob_name TEXT NOT NULL,
    room_key TEXT NOT NULL,
    area TEXT,
    last_killed_at REAL,
    last_killed_iso TEXT,
    last_seen_at REAL,
    last_seen_iso TEXT,
    avg_respawn_sec REAL,
    min_respawn_sec REAL,
    max_respawn_sec REAL,
    samples INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY(mob_name, room_key)
);

CREATE TABLE IF NOT EXISTS keep_ladder_gates (
    class_name TEXT NOT NULL,
    mob_name TEXT NOT NULL,
    min_level INTEGER NOT NULL,
    wins INTEGER NOT NULL DEFAULT 0,
    losses INTEGER NOT NULL DEFAULT 0,
    flees INTEGER NOT NULL DEFAULT 0,
    last_outcome TEXT,
    updated_at TEXT NOT NULL,
    PRIMARY KEY(class_name, mob_name)
);

CREATE TABLE IF NOT EXISTS farm_stats (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    mob_name TEXT NOT NULL,
    char_class TEXT,
    char_level INTEGER,
    kills INTEGER NOT NULL DEFAULT 0,
    xp_gained INTEGER NOT NULL DEFAULT 0,
    duration_sec REAL NOT NULL DEFAULT 0.0,
    xp_per_hour REAL NOT NULL DEFAULT 0.0,
    hp_lost INTEGER NOT NULL DEFAULT 0,
    heals_used INTEGER NOT NULL DEFAULT 0,
    outcome TEXT NOT NULL DEFAULT 'completed',
    stop_reason TEXT,
    detail_json TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS catalogue_coverage (
    bracket TEXT NOT NULL,
    area TEXT NOT NULL,
    mobs_known INTEGER NOT NULL DEFAULT 0,
    mobs_with_drops_logged INTEGER NOT NULL DEFAULT 0,
    mobs_3plus_kills INTEGER NOT NULL DEFAULT 0,
    kills_logged INTEGER NOT NULL DEFAULT 0,
    items_known INTEGER NOT NULL DEFAULT 0,
    shops_known INTEGER NOT NULL DEFAULT 0,
    shops_listed INTEGER NOT NULL DEFAULT 0,
    phase TEXT NOT NULL DEFAULT 'learning',
    updated_at TEXT NOT NULL,
    PRIMARY KEY(bracket, area)
);

CREATE TABLE IF NOT EXISTS area_ladder (
    area TEXT PRIMARY KEY,
    min_level INTEGER NOT NULL DEFAULT 1,
    max_level INTEGER NOT NULL DEFAULT 100,
    hub TEXT,
    source TEXT NOT NULL DEFAULT 'user_seed',
    verified INTEGER NOT NULL DEFAULT 0,
    route_hint TEXT,
    notes TEXT,
    est_xp_per_hour REAL NOT NULL DEFAULT 0.0,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS roaming_aggro (
    mob_pattern TEXT PRIMARY KEY,
    mob_name TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT 'user_seed',
    last_room_key TEXT,
    last_area TEXT,
    last_seen_at TEXT,
    incidents INTEGER NOT NULL DEFAULT 1,
    notes TEXT,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS knat_entities (
    entity_key TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    role TEXT NOT NULL,
    room_key TEXT,
    room_vnum INTEGER,
    is_mobile INTEGER NOT NULL DEFAULT 0,
    details_json TEXT NOT NULL DEFAULT '{}',
    last_seen TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS knat_budget_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    item_name TEXT NOT NULL,
    item_key TEXT,
    category TEXT NOT NULL,
    price INTEGER NOT NULL DEFAULT 0,
    currency TEXT NOT NULL DEFAULT 'gold',
    charisma_seen INTEGER,
    gold_before INTEGER,
    gold_after INTEGER,
    status TEXT NOT NULL DEFAULT 'purchased',
    reason TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS npc_instructions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    npc TEXT NOT NULL,
    text TEXT NOT NULL,
    phrase TEXT NOT NULL,
    context TEXT NOT NULL DEFAULT 'general',
    used INTEGER NOT NULL DEFAULT 0,
    outcome TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(npc, phrase, context)
);

CREATE TABLE IF NOT EXISTS lessons (
    context_key TEXT NOT NULL,
    action TEXT NOT NULL,
    outcome TEXT NOT NULL DEFAULT '',
    success_count INTEGER NOT NULL DEFAULT 0,
    fail_count INTEGER NOT NULL DEFAULT 0,
    last_seen TEXT NOT NULL,
    adjustment TEXT,
    expires REAL,
    PRIMARY KEY(context_key, action)
);

CREATE TABLE IF NOT EXISTS fix_rules (
    rule_id TEXT PRIMARY KEY,
    trigger_pattern TEXT NOT NULL,
    fix_action TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT 'learned',
    confidence REAL NOT NULL DEFAULT 0.5,
    applied_count INTEGER NOT NULL DEFAULT 0,
    success_count INTEGER NOT NULL DEFAULT 0,
    fail_count INTEGER NOT NULL DEFAULT 0,
    active INTEGER NOT NULL DEFAULT 1,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS supervisor_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    ts_iso TEXT NOT NULL,
    mode TEXT NOT NULL,
    activity TEXT NOT NULL,
    ladder_level INTEGER NOT NULL DEFAULT 0,
    reason TEXT,
    lesson TEXT,
    fix_applied TEXT
);

CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_type TEXT NOT NULL,
    target TEXT,
    area TEXT,
    char_name TEXT,
    class_name TEXT,
    start_level INTEGER,
    end_level INTEGER,
    start_xp INTEGER,
    end_xp INTEGER,
    xp_gained INTEGER NOT NULL DEFAULT 0,
    gold_gained INTEGER NOT NULL DEFAULT 0,
    copper_gained INTEGER NOT NULL DEFAULT 0,
    kills INTEGER NOT NULL DEFAULT 0,
    deaths INTEGER NOT NULL DEFAULT 0,
    flees INTEGER NOT NULL DEFAULT 0,
    heals_cast INTEGER NOT NULL DEFAULT 0,
    consumables_used INTEGER NOT NULL DEFAULT 0,
    commands_sent INTEGER NOT NULL DEFAULT 0,
    command_failures INTEGER NOT NULL DEFAULT 0,
    command_failure_rate REAL NOT NULL DEFAULT 0.0,
    timeouts INTEGER NOT NULL DEFAULT 0,
    duration_sec REAL NOT NULL DEFAULT 0.0,
    xp_per_hour REAL NOT NULL DEFAULT 0.0,
    gold_per_hour REAL NOT NULL DEFAULT 0.0,
    copper_per_hour REAL NOT NULL DEFAULT 0.0,
    kills_per_hour REAL NOT NULL DEFAULT 0.0,
    raw_log_start_id INTEGER,
    raw_log_end_id INTEGER,
    outcome TEXT NOT NULL DEFAULT 'running',
    analyzed INTEGER NOT NULL DEFAULT 0,
    summary_json TEXT NOT NULL DEFAULT '{}',
    started_at TEXT NOT NULL,
    ended_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_runs_analyzed ON runs(analyzed, started_at);

CREATE TABLE IF NOT EXISTS death_analyses (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id INTEGER,
    ts TEXT NOT NULL,
    char_name TEXT,
    class_name TEXT,
    level INTEGER,
    mob_name TEXT,
    room_key TEXT,
    room_vnum INTEGER,
    area TEXT,
    hp_before INTEGER,
    hp_max INTEGER,
    expected_burst INTEGER,
    observed_burst INTEGER,
    bp_at_death INTEGER,
    primary_cause TEXT NOT NULL,
    evidence_json TEXT NOT NULL DEFAULT '{}',
    recommendations_json TEXT NOT NULL DEFAULT '[]',
    override_applied TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS tactical_overrides (
    scope_key TEXT PRIMARY KEY,
    heal_hp_pct REAL,
    flee_hp_pct REAL,
    pre_buff_required INTEGER,
    require_full_hp_before_pull INTEGER,
    notes TEXT,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS adaptive_params (
    scope TEXT PRIMARY KEY,
    rest_hp_mult REAL NOT NULL DEFAULT 1.4,
    heal_hp_pct REAL NOT NULL DEFAULT 0.55,
    flee_hp_pct REAL NOT NULL DEFAULT 0.35,
    preferred_style TEXT,
    gear_weights_json TEXT NOT NULL DEFAULT '{}',
    extra_json TEXT NOT NULL DEFAULT '{}',
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS strategy_experiments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    domain TEXT NOT NULL,
    scope TEXT NOT NULL,
    hypothesis TEXT NOT NULL,
    param_key TEXT NOT NULL,
    old_value_json TEXT NOT NULL,
    new_value_json TEXT NOT NULL,
    baseline_metric REAL NOT NULL,
    trial_metric REAL,
    baseline_samples INTEGER NOT NULL,
    trial_samples INTEGER NOT NULL DEFAULT 0,
    target_samples INTEGER NOT NULL DEFAULT 5,
    status TEXT NOT NULL DEFAULT 'active',
    created_at TEXT NOT NULL,
    evaluated_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_strategy_experiments_status
    ON strategy_experiments(domain, scope, status);

CREATE TABLE IF NOT EXISTS process_lessons (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    domain TEXT NOT NULL,
    scope TEXT NOT NULL,
    lesson_key TEXT UNIQUE NOT NULL,
    trigger_condition TEXT NOT NULL,
    action_json TEXT NOT NULL,
    confidence REAL NOT NULL DEFAULT 0.5,
    wins INTEGER NOT NULL DEFAULT 0,
    regressions INTEGER NOT NULL DEFAULT 0,
    evidence_json TEXT NOT NULL DEFAULT '{}',
    active INTEGER NOT NULL DEFAULT 1,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS mastery_snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    char_name TEXT,
    level INTEGER,
    max_mortal_level INTEGER NOT NULL DEFAULT 100,
    glory INTEGER NOT NULL DEFAULT 0,
    areas_total INTEGER NOT NULL DEFAULT 0,
    areas_reached INTEGER NOT NULL DEFAULT 0,
    areas_explored_pct REAL NOT NULL DEFAULT 0.0,
    rooms_total INTEGER NOT NULL DEFAULT 0,
    rooms_frontier_clear INTEGER NOT NULL DEFAULT 0,
    rooms_frontier_clear_pct REAL NOT NULL DEFAULT 0.0,
    mobs_total INTEGER NOT NULL DEFAULT 0,
    mobs_catalogued INTEGER NOT NULL DEFAULT 0,
    mobs_catalogued_pct REAL NOT NULL DEFAULT 0.0,
    items_total INTEGER NOT NULL DEFAULT 0,
    items_catalogued INTEGER NOT NULL DEFAULT 0,
    items_catalogued_pct REAL NOT NULL DEFAULT 0.0,
    shops_total INTEGER NOT NULL DEFAULT 0,
    shops_catalogued INTEGER NOT NULL DEFAULT 0,
    shops_catalogued_pct REAL NOT NULL DEFAULT 0.0,
    quests_solvable_total INTEGER NOT NULL DEFAULT 0,
    quests_completed INTEGER NOT NULL DEFAULT 0,
    quests_needs_review INTEGER NOT NULL DEFAULT 0,
    quests_completed_pct REAL NOT NULL DEFAULT 0.0,
    helps_commands_total INTEGER NOT NULL DEFAULT 0,
    helps_commands_verified INTEGER NOT NULL DEFAULT 0,
    helps_and_commands_pct REAL NOT NULL DEFAULT 0.0,
    overall_mastery_pct REAL NOT NULL DEFAULT 0.0,
    metrics_json TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS mob_encounters (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    encounter_uid TEXT,
    ts TEXT NOT NULL,
    utc_epoch REAL NOT NULL,
    mob_name TEXT NOT NULL,
    norm_mob_name TEXT NOT NULL,
    mob_keywords_json TEXT NOT NULL DEFAULT '[]',
    is_partial_identity INTEGER NOT NULL DEFAULT 0,
    outcome TEXT NOT NULL,
    observation_source TEXT NOT NULL DEFAULT 'live',
    player_level INTEGER,
    player_max_hp INTEGER,
    gear_score REAL,
    weapon_type TEXT,
    equipped_count INTEGER,
    level_band TEXT NOT NULL DEFAULT 'unknown',
    gear_band TEXT NOT NULL DEFAULT 'unknown',
    duration_sec REAL,
    rounds INTEGER,
    xp_gained INTEGER,
    damage_taken INTEGER,
    max_burst INTEGER,
    avg_dpr REAL,
    round_damages_json TEXT,
    clean_damage_taken INTEGER,
    clean_max_burst INTEGER,
    clean_avg_dpr REAL,
    clean_round_damages_json TEXT,
    clean_rounds_count INTEGER NOT NULL DEFAULT 0,
    confounded_rounds_count INTEGER NOT NULL DEFAULT 0,
    healing_observed INTEGER NOT NULL DEFAULT 0,
    regen_observed INTEGER NOT NULL DEFAULT 0,
    dot_damage_observed INTEGER NOT NULL DEFAULT 0,
    multi_opponent_observed INTEGER NOT NULL DEFAULT 0,
    measurement_confidence TEXT,
    attribution_summary_json TEXT,
    special_attacks_json TEXT NOT NULL DEFAULT '[]',
    mob_level INTEGER,
    consider_text TEXT,
    room_key TEXT,
    room_vnum INTEGER,
    area TEXT,
    notes TEXT
);

CREATE INDEX IF NOT EXISTS idx_mob_encounters_norm ON mob_encounters(norm_mob_name, utc_epoch);
CREATE INDEX IF NOT EXISTS idx_mob_encounters_strata ON mob_encounters(norm_mob_name, level_band, gear_band, utc_epoch);

CREATE TABLE IF NOT EXISTS combat_rounds (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    encounter_id INTEGER,
    encounter_uid TEXT NOT NULL,
    round_num INTEGER NOT NULL,
    utc_epoch REAL NOT NULL,
    mob_name TEXT,
    norm_mob_name TEXT,
    actor TEXT,
    attribution_confidence TEXT NOT NULL DEFAULT 'certain',
    round_start_hp INTEGER,
    round_end_hp INTEGER,
    hp_max INTEGER,
    hp_delta INTEGER,
    round_start_res INTEGER,
    round_end_res INTEGER,
    res_type TEXT,
    res_delta INTEGER,
    explicit_incoming_dmg INTEGER,
    explicit_outgoing_dmg INTEGER,
    explicit_healing INTEGER,
    explicit_regen INTEGER,
    explicit_dot_dmg INTEGER,
    clean_incoming_dmg INTEGER,
    confounded INTEGER NOT NULL DEFAULT 0,
    confound_reasons_json TEXT NOT NULL DEFAULT '[]',
    event_counts_json TEXT NOT NULL DEFAULT '{}',
    opponents_json TEXT NOT NULL DEFAULT '[]',
    duration_sec REAL,
    observation_source TEXT NOT NULL DEFAULT 'live',
    FOREIGN KEY(encounter_id) REFERENCES mob_encounters(id)
);

CREATE INDEX IF NOT EXISTS idx_combat_rounds_enc ON combat_rounds(encounter_id, round_num);
CREATE INDEX IF NOT EXISTS idx_combat_rounds_uid ON combat_rounds(encounter_uid, round_num);

CREATE TABLE IF NOT EXISTS combat_round_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    encounter_id INTEGER,
    encounter_uid TEXT NOT NULL,
    round_id INTEGER,
    round_num INTEGER,
    post_kill_window INTEGER NOT NULL DEFAULT 0,
    utc_epoch REAL NOT NULL,
    seq_in_fight INTEGER NOT NULL,
    category TEXT NOT NULL,
    event_kind TEXT NOT NULL,
    actor TEXT,
    target TEXT,
    attributed_mob TEXT,
    attribution_confidence TEXT NOT NULL DEFAULT 'certain',
    attack TEXT,
    verb TEXT,
    severity_tier INTEGER,
    amount INTEGER,
    amount_known INTEGER NOT NULL DEFAULT 0,
    affect_name TEXT,
    affect_polarity TEXT,
    raw_ansi TEXT NOT NULL,
    plain_text TEXT NOT NULL,
    observation_source TEXT NOT NULL DEFAULT 'live',
    extra_json TEXT NOT NULL DEFAULT '{}',
    FOREIGN KEY(encounter_id) REFERENCES mob_encounters(id),
    FOREIGN KEY(round_id) REFERENCES combat_rounds(id)
);

CREATE INDEX IF NOT EXISTS idx_combat_round_events_enc ON combat_round_events(encounter_id, seq_in_fight);
CREATE INDEX IF NOT EXISTS idx_combat_round_events_uid ON combat_round_events(encounter_uid, seq_in_fight);
CREATE INDEX IF NOT EXISTS idx_combat_round_events_cat ON combat_round_events(category);

CREATE TABLE IF NOT EXISTS knowledge_claims (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    claim_key TEXT NOT NULL UNIQUE,
    conflict_slot_key TEXT NOT NULL,
    assertion_sig TEXT NOT NULL,
    domain TEXT NOT NULL,
    subject TEXT NOT NULL,
    norm_subject TEXT NOT NULL,
    predicate TEXT NOT NULL,
    claim_summary TEXT NOT NULL,
    source_type TEXT NOT NULL,
    source_table TEXT,
    source_topic TEXT,
    source_entity TEXT,
    source_text TEXT NOT NULL,
    source_text_hash TEXT NOT NULL,
    source_doc_hash TEXT,
    parser_version TEXT NOT NULL,
    applicable_class TEXT,
    applicable_race TEXT,
    applicable_alignment TEXT,
    applicable_min_level INTEGER,
    applicable_max_level INTEGER,
    applicable_context TEXT,
    conditions_json TEXT NOT NULL DEFAULT '{}',
    prerequisites_json TEXT NOT NULL DEFAULT '[]',
    costs_json TEXT NOT NULL DEFAULT '{}',
    effects_json TEXT NOT NULL DEFAULT '{}',
    restrictions_json TEXT NOT NULL DEFAULT '{}',
    verification_status TEXT NOT NULL DEFAULT 'unverified',
    confidence REAL NOT NULL DEFAULT 0.35,
    is_ambiguous INTEGER NOT NULL DEFAULT 0,
    ambiguity_reason TEXT,
    corroboration_count INTEGER NOT NULL DEFAULT 0,
    refutation_count INTEGER NOT NULL DEFAULT 0,
    has_conflict INTEGER NOT NULL DEFAULT 0,
    conflicts_with_json TEXT NOT NULL DEFAULT '[]',
    active INTEGER NOT NULL DEFAULT 1,
    superseded_by_claim_id INTEGER,
    metadata_json TEXT NOT NULL DEFAULT '{}',
    captured_at_utc REAL NOT NULL,
    captured_at_iso TEXT NOT NULL,
    updated_at_utc REAL NOT NULL,
    updated_at_iso TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_kc_subject ON knowledge_claims(norm_subject, predicate);
CREATE INDEX IF NOT EXISTS idx_kc_conflict_slot ON knowledge_claims(conflict_slot_key, active);
CREATE INDEX IF NOT EXISTS idx_kc_source ON knowledge_claims(source_type, source_topic);
CREATE INDEX IF NOT EXISTS idx_kc_status ON knowledge_claims(verification_status, is_ambiguous, has_conflict);
CREATE INDEX IF NOT EXISTS idx_kc_domain ON knowledge_claims(domain, active);

CREATE TABLE IF NOT EXISTS knowledge_claim_evidence (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    claim_id INTEGER NOT NULL,
    evidence_type TEXT NOT NULL,
    relation TEXT NOT NULL,
    source_type TEXT NOT NULL,
    source_table TEXT,
    source_topic TEXT,
    source_entity TEXT,
    speaker TEXT,
    source_text TEXT NOT NULL,
    source_text_hash TEXT NOT NULL,
    source_doc_hash TEXT,
    parser_version TEXT NOT NULL,
    conditions_json TEXT NOT NULL DEFAULT '{}',
    details_json TEXT NOT NULL DEFAULT '{}',
    observed_at_utc REAL NOT NULL,
    observed_at_iso TEXT NOT NULL,
    FOREIGN KEY(claim_id) REFERENCES knowledge_claims(id)
);

CREATE INDEX IF NOT EXISTS idx_kce_claim ON knowledge_claim_evidence(claim_id, observed_at_utc);
CREATE INDEX IF NOT EXISTS idx_kce_hash ON knowledge_claim_evidence(source_text_hash, relation);

CREATE TABLE IF NOT EXISTS knowledge_unparsed_segments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_table TEXT NOT NULL DEFAULT 'help_topics',
    source_topic TEXT NOT NULL,
    source_entity TEXT,
    segment_index INTEGER NOT NULL DEFAULT 0,
    raw_text TEXT NOT NULL,
    plain_text TEXT NOT NULL,
    text_hash TEXT NOT NULL,
    source_doc_hash TEXT,
    reason TEXT NOT NULL,
    parser_version TEXT NOT NULL,
    resolved INTEGER NOT NULL DEFAULT 0,
    metadata_json TEXT NOT NULL DEFAULT '{}',
    captured_at_utc REAL NOT NULL,
    captured_at_iso TEXT NOT NULL,
    UNIQUE(source_table, source_topic, text_hash, parser_version)
);

CREATE INDEX IF NOT EXISTS idx_kus_topic ON knowledge_unparsed_segments(source_topic, resolved);
CREATE INDEX IF NOT EXISTS idx_kus_reason ON knowledge_unparsed_segments(reason, resolved);

CREATE TABLE IF NOT EXISTS discovered_portals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    room_key TEXT NOT NULL,
    keyword TEXT NOT NULL,
    enter_command TEXT NOT NULL,
    dest_room_key TEXT,
    dest_area TEXT,
    min_level INTEGER,
    notes TEXT,
    verified INTEGER NOT NULL DEFAULT 0,
    last_used_ts REAL,
    created_at TEXT NOT NULL,
    UNIQUE(room_key, enter_command)
);

CREATE TABLE IF NOT EXISTS discovered_transports (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    room_key TEXT NOT NULL,
    transport_type TEXT NOT NULL DEFAULT 'ship',
    transport_name TEXT,
    board_command TEXT NOT NULL,
    dest_room_key TEXT,
    dest_area TEXT,
    fare_copper INTEGER NOT NULL DEFAULT 0,
    wait_cue TEXT,
    dock_cue TEXT,
    verified INTEGER NOT NULL DEFAULT 0,
    last_used_ts REAL,
    created_at TEXT NOT NULL,
    UNIQUE(room_key, board_command)
);

CREATE TABLE IF NOT EXISTS room_special_triggers (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    room_key TEXT NOT NULL,
    trigger_command TEXT NOT NULL,
    trigger_type TEXT NOT NULL DEFAULT 'special',
    hint_text TEXT,
    dest_room_key TEXT,
    success_count INTEGER NOT NULL DEFAULT 0,
    fail_count INTEGER NOT NULL DEFAULT 0,
    last_used_ts REAL,
    created_at TEXT NOT NULL,
    UNIQUE(room_key, trigger_command)
);

CREATE TABLE IF NOT EXISTS gear_swap_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    slot TEXT NOT NULL,
    old_item_key TEXT,
    new_item_key TEXT,
    old_item_name TEXT,
    new_item_name TEXT,
    outcome TEXT NOT NULL DEFAULT 'applied',
    reason TEXT,
    hitroll_delta INTEGER NOT NULL DEFAULT 0,
    damroll_delta INTEGER NOT NULL DEFAULT 0,
    ts_utc REAL NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_gear_swap_slot_ts ON gear_swap_history(slot, ts_utc);

CREATE TABLE IF NOT EXISTS damage_verb_observations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    encounter_id INTEGER,
    encounter_uid TEXT,
    round_id INTEGER,
    round_num INTEGER,
    utc_epoch REAL NOT NULL,
    direction TEXT NOT NULL DEFAULT 'incoming',
    raw_line TEXT NOT NULL,
    plain_text TEXT NOT NULL,
    verb TEXT NOT NULL,
    attack TEXT,
    severity_tier INTEGER,
    explicit_amount INTEGER,
    attributed_hp_loss INTEGER,
    hp_before INTEGER,
    hp_after INTEGER,
    hp_max INTEGER,
    attributable INTEGER NOT NULL DEFAULT 0,
    attribution_source TEXT NOT NULL DEFAULT 'confounded',
    confounded INTEGER NOT NULL DEFAULT 0,
    confound_reason TEXT,
    mob_name TEXT,
    norm_mob_name TEXT,
    mob_level INTEGER,
    player_level INTEGER,
    player_class TEXT,
    armor INTEGER,
    weapon_type TEXT,
    provenance TEXT NOT NULL DEFAULT 'live_mud',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_dvo_verb_dir_attr ON damage_verb_observations(verb, direction, attributable);
CREATE INDEX IF NOT EXISTS idx_dvo_mob ON damage_verb_observations(norm_mob_name, direction);

CREATE TABLE IF NOT EXISTS damage_verb_stats (
    verb_key TEXT PRIMARY KEY,
    direction TEXT NOT NULL DEFAULT 'incoming',
    verb TEXT NOT NULL,
    severity_tier INTEGER,
    sample_count INTEGER NOT NULL DEFAULT 0,
    clean_sample_count INTEGER NOT NULL DEFAULT 0,
    confounded_sample_count INTEGER NOT NULL DEFAULT 0,
    min_dmg INTEGER,
    max_dmg INTEGER,
    mean_dmg REAL NOT NULL DEFAULT 0.0,
    m2_dmg REAL NOT NULL DEFAULT 0.0,
    variance_dmg REAL NOT NULL DEFAULT 0.0,
    stddev_dmg REAL NOT NULL DEFAULT 0.0,
    confidence REAL NOT NULL DEFAULT 0.0,
    provenance TEXT NOT NULL DEFAULT 'empirical',
    last_seen_utc REAL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS verification_runs (
    run_id TEXT PRIMARY KEY,
    status TEXT NOT NULL DEFAULT 'running',
    mode TEXT NOT NULL DEFAULT 'autonomous_live',
    started_at TEXT NOT NULL,
    ended_at TEXT,
    char_name TEXT,
    char_level INTEGER,
    transport_mode TEXT,
    current_test_id TEXT,
    summary_json TEXT NOT NULL DEFAULT '{}',
    report_path TEXT,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS verification_ledger (
    test_id TEXT PRIMARY KEY,
    suite TEXT NOT NULL,
    title TEXT NOT NULL,
    risk_level TEXT NOT NULL,
    execution_mode TEXT NOT NULL DEFAULT 'live_mud',
    status TEXT NOT NULL DEFAULT 'NOT_TESTED',
    last_run_id TEXT,
    attempts INTEGER NOT NULL DEFAULT 0,
    pass_count INTEGER NOT NULL DEFAULT 0,
    fail_count INTEGER NOT NULL DEFAULT 0,
    confidence REAL NOT NULL DEFAULT 0.0,
    evidence_summary TEXT,
    evidence_json TEXT NOT NULL DEFAULT '{}',
    missing_requirement TEXT,
    prerequisites_json TEXT NOT NULL DEFAULT '[]',
    last_char_name TEXT,
    last_char_level INTEGER,
    last_room_key TEXT,
    last_started_at TEXT,
    last_completed_at TEXT,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_verification_ledger_suite ON verification_ledger(suite, status);

CREATE TABLE IF NOT EXISTS telnet_capture_sessions (
    capture_id TEXT PRIMARY KEY,
    label TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT 'live_stream',
    provenance TEXT NOT NULL DEFAULT 'captured_raw',
    seed INTEGER,
    timing_mode TEXT NOT NULL DEFAULT 'realtime',
    initial_state_json TEXT NOT NULL DEFAULT '{}',
    initial_room_json TEXT NOT NULL DEFAULT '{}',
    metadata_json TEXT NOT NULL DEFAULT '{}',
    event_count INTEGER NOT NULL DEFAULT 0,
    started_at TEXT NOT NULL,
    ended_at TEXT,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS telnet_capture_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    capture_id TEXT NOT NULL REFERENCES telnet_capture_sessions(capture_id) ON DELETE CASCADE,
    seq INTEGER NOT NULL,
    rel_ts_sec REAL NOT NULL DEFAULT 0.0,
    wall_ts_utc TEXT NOT NULL,
    direction TEXT NOT NULL DEFAULT 'inbound',
    raw_ansi TEXT NOT NULL,
    plain_text TEXT NOT NULL,
    raw_b64 TEXT,
    is_prompt_hint INTEGER NOT NULL DEFAULT 0,
    parsed_kind TEXT,
    pre_state_json TEXT,
    post_state_json TEXT,
    pre_room_json TEXT,
    post_room_json TEXT,
    UNIQUE(capture_id, seq)
);
CREATE INDEX IF NOT EXISTS idx_telnet_capture_events_sess_seq ON telnet_capture_events(capture_id, seq);

CREATE TABLE IF NOT EXISTS sim_verification_runs (
    sim_run_id TEXT PRIMARY KEY,
    mode TEXT NOT NULL,
    scenario_name TEXT NOT NULL,
    capture_id TEXT,
    seed INTEGER,
    provenance TEXT NOT NULL DEFAULT 'simulated',
    status TEXT NOT NULL DEFAULT 'RUNNING',
    steps_executed INTEGER NOT NULL DEFAULT 0,
    commands_issued INTEGER NOT NULL DEFAULT 0,
    checks_passed INTEGER NOT NULL DEFAULT 0,
    checks_failed INTEGER NOT NULL DEFAULT 0,
    expected_json TEXT NOT NULL DEFAULT '{}',
    actual_json TEXT NOT NULL DEFAULT '{}',
    defects_json TEXT NOT NULL DEFAULT '[]',
    started_at TEXT NOT NULL,
    ended_at TEXT,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_sim_verification_runs_scenario ON sim_verification_runs(scenario_name, started_at);

CREATE TABLE IF NOT EXISTS sim_verification_steps (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    sim_run_id TEXT NOT NULL REFERENCES sim_verification_runs(sim_run_id) ON DELETE CASCADE,
    seq INTEGER NOT NULL,
    sim_ts_sec REAL NOT NULL DEFAULT 0.0,
    input_line TEXT,
    parsed_events_json TEXT NOT NULL DEFAULT '[]',
    decision_task TEXT,
    decision_reason TEXT,
    attempted_cmd TEXT,
    gate_outcome TEXT,
    sim_response_json TEXT NOT NULL DEFAULT '[]',
    pre_state_json TEXT NOT NULL DEFAULT '{}',
    post_state_json TEXT NOT NULL DEFAULT '{}',
    anomalies_json TEXT NOT NULL DEFAULT '[]'
);
CREATE INDEX IF NOT EXISTS idx_sim_verification_steps_run_seq ON sim_verification_steps(sim_run_id, seq);

CREATE TABLE IF NOT EXISTS decision_traces (
    trace_id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    capture_id TEXT,
    seq INTEGER NOT NULL,
    started_at TEXT NOT NULL,
    ended_at TEXT NOT NULL,
    duration_ms REAL NOT NULL DEFAULT 0.0,
    originating_objective TEXT NOT NULL DEFAULT 'direct_or_reactive',
    planner_task TEXT NOT NULL DEFAULT 'direct',
    planner_reason TEXT NOT NULL DEFAULT '',
    planner_target TEXT,
    modules_involved_json TEXT NOT NULL DEFAULT '[]',
    active_method TEXT NOT NULL DEFAULT '',
    command TEXT NOT NULL,
    command_norm TEXT NOT NULL,
    cooldown_key TEXT NOT NULL DEFAULT '',
    gate_outcome TEXT NOT NULL,
    failure_reason TEXT,
    redundant_blocked INTEGER NOT NULL DEFAULT 0,
    new_info_expected INTEGER NOT NULL DEFAULT 1,
    new_info_reason TEXT NOT NULL DEFAULT '',
    pre_state_json TEXT NOT NULL DEFAULT '{}',
    post_state_json TEXT NOT NULL DEFAULT '{}',
    state_changed INTEGER NOT NULL DEFAULT 0,
    response_lines_json TEXT NOT NULL DEFAULT '[]',
    response_hash TEXT NOT NULL DEFAULT '',
    raw_event_seq_start INTEGER,
    raw_event_seq_end INTEGER,
    provenance TEXT NOT NULL DEFAULT 'observed'
);
CREATE INDEX IF NOT EXISTS idx_decision_traces_sess_seq ON decision_traces(session_id, seq);
CREATE INDEX IF NOT EXISTS idx_decision_traces_cmd_outcome ON decision_traces(command_norm, gate_outcome);
CREATE INDEX IF NOT EXISTS idx_decision_traces_prov ON decision_traces(provenance);

CREATE TABLE IF NOT EXISTS autonomous_diagnoses (
    diagnosis_id TEXT PRIMARY KEY,
    fingerprint TEXT NOT NULL UNIQUE,
    category TEXT NOT NULL,
    severity TEXT NOT NULL DEFAULT 'medium',
    status TEXT NOT NULL DEFAULT 'open',
    provenance TEXT NOT NULL DEFAULT 'observed',
    summary TEXT NOT NULL,
    decision_reconstruction TEXT NOT NULL,
    root_cause TEXT NOT NULL,
    responsible_module TEXT NOT NULL,
    responsible_symbol TEXT NOT NULL,
    responsible_line_hint INTEGER,
    recommended_action TEXT NOT NULL,
    alternative_action TEXT NOT NULL DEFAULT 'replan',
    recurrence_count INTEGER NOT NULL DEFAULT 1,
    first_seen_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL,
    last_trace_id TEXT,
    sample_trace_ids_json TEXT NOT NULL DEFAULT '[]',
    evidence_json TEXT NOT NULL DEFAULT '{}',
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_autonomous_diagnoses_cat_status ON autonomous_diagnoses(category, status);
CREATE INDEX IF NOT EXISTS idx_autonomous_diagnoses_mod ON autonomous_diagnoses(responsible_module);

CREATE TABLE IF NOT EXISTS remediation_records (
    remediation_id TEXT PRIMARY KEY,
    diagnosis_id TEXT NOT NULL REFERENCES autonomous_diagnoses(diagnosis_id) ON DELETE CASCADE,
    fingerprint TEXT NOT NULL,
    target_module TEXT NOT NULL,
    target_symbol TEXT NOT NULL DEFAULT '',
    change_kind TEXT NOT NULL DEFAULT 'code_patch',
    description TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'proposed',
    authorized_by TEXT,
    authorization_scope TEXT,
    active_paths_snapshot_json TEXT NOT NULL DEFAULT '[]',
    backup_path TEXT,
    patch_summary TEXT NOT NULL DEFAULT '',
    diff_sha256 TEXT,
    restart_required INTEGER NOT NULL DEFAULT 1,
    restart_completed_at TEXT,
    regression_result_json TEXT NOT NULL DEFAULT '{}',
    live_verification_result_json TEXT NOT NULL DEFAULT '{}',
    provenance TEXT NOT NULL DEFAULT 'inferred',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_remediation_records_diag ON remediation_records(diagnosis_id, status);

CREATE TABLE IF NOT EXISTS diagnosis_verification_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    diagnosis_id TEXT NOT NULL REFERENCES autonomous_diagnoses(diagnosis_id) ON DELETE CASCADE,
    remediation_id TEXT REFERENCES remediation_records(remediation_id) ON DELETE SET NULL,
    evidence_source TEXT NOT NULL,
    provenance TEXT NOT NULL,
    outcome TEXT NOT NULL,
    reason TEXT NOT NULL DEFAULT '',
    trace_id TEXT,
    capture_id TEXT,
    evidence_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_diag_verif_diag ON diagnosis_verification_log(diagnosis_id, created_at);

-- Exhaustive HLIST manifest, immutable verbatim archive, and world intelligence tables
CREATE TABLE IF NOT EXISTS hlist_crawl_runs (
    run_id TEXT PRIMARY KEY,
    source_command TEXT NOT NULL DEFAULT 'hlist 0 100',
    expected_total INTEGER NOT NULL DEFAULT 0,
    captured_count INTEGER NOT NULL DEFAULT 0,
    refused_count INTEGER NOT NULL DEFAULT 0,
    immortal_only_count INTEGER NOT NULL DEFAULT 0,
    failed_count INTEGER NOT NULL DEFAULT 0,
    pending_count INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'running',
    char_name TEXT,
    char_level INTEGER,
    started_at TEXT NOT NULL,
    completed_at TEXT,
    notes TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS hlist_manifest (
    primary_keyword TEXT PRIMARY KEY,
    min_level INTEGER NOT NULL DEFAULT 0,
    hlist_level_seen INTEGER,
    aliases_json TEXT NOT NULL DEFAULT '[]',
    keywords_raw TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'pending',
    attempts INTEGER NOT NULL DEFAULT 0,
    max_attempts INTEGER NOT NULL DEFAULT 4,
    last_error TEXT,
    next_retry_at REAL,
    body_sha256 TEXT,
    first_seen_at TEXT NOT NULL,
    last_attempt_at TEXT,
    captured_at TEXT,
    hlist_run_id TEXT,
    source_command TEXT NOT NULL DEFAULT 'hlist 0 100'
);
CREATE INDEX IF NOT EXISTS idx_hlist_manifest_status ON hlist_manifest(status, next_retry_at, min_level);

CREATE TABLE IF NOT EXISTS help_entry_archive (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    primary_keyword TEXT NOT NULL,
    body_sha256 TEXT NOT NULL,
    body_raw_ansi TEXT NOT NULL,
    body_plain TEXT NOT NULL,
    byte_length INTEGER NOT NULL,
    line_count INTEGER NOT NULL,
    captured_by_char TEXT,
    source_command TEXT NOT NULL DEFAULT '',
    captured_at TEXT NOT NULL,
    UNIQUE(primary_keyword, body_sha256)
);
CREATE INDEX IF NOT EXISTS idx_help_archive_kw ON help_entry_archive(primary_keyword, captured_at);

CREATE TABLE IF NOT EXISTS world_knowledge_entries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    entry_key TEXT NOT NULL,
    category TEXT NOT NULL,
    name TEXT NOT NULL,
    source_topic TEXT NOT NULL DEFAULT '',
    source_sha256 TEXT NOT NULL DEFAULT '',
    summary TEXT NOT NULL DEFAULT '',
    structured_json TEXT NOT NULL DEFAULT '{}',
    provenance TEXT NOT NULL DEFAULT 'documented',
    confidence REAL NOT NULL DEFAULT 0.75,
    updated_at TEXT NOT NULL,
    UNIQUE(entry_key, provenance)
);
CREATE INDEX IF NOT EXISTS idx_wke_cat_name ON world_knowledge_entries(category, name);
CREATE INDEX IF NOT EXISTS idx_wke_topic ON world_knowledge_entries(source_topic, source_sha256);

CREATE TABLE IF NOT EXISTS ascii_maps (
    map_id TEXT PRIMARY KEY,
    source_topic TEXT NOT NULL,
    source_sha256 TEXT NOT NULL,
    area_name TEXT,
    title TEXT NOT NULL DEFAULT '',
    raw_map_ansi TEXT NOT NULL,
    raw_map_plain TEXT NOT NULL,
    nodes_json TEXT NOT NULL DEFAULT '[]',
    edges_json TEXT NOT NULL DEFAULT '[]',
    associated_room_vnums_json TEXT NOT NULL DEFAULT '[]',
    provenance TEXT NOT NULL DEFAULT 'documented',
    confidence REAL NOT NULL DEFAULT 0.75,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_ascii_maps_area ON ascii_maps(area_name);
CREATE INDEX IF NOT EXISTS idx_ascii_maps_topic ON ascii_maps(source_topic);

CREATE TABLE IF NOT EXISTS ascii_map_connections (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    map_id TEXT NOT NULL REFERENCES ascii_maps(map_id) ON DELETE CASCADE,
    from_label TEXT NOT NULL,
    to_label TEXT NOT NULL,
    direction TEXT NOT NULL,
    connector_symbol TEXT NOT NULL DEFAULT '',
    from_area TEXT,
    to_area TEXT,
    from_room_vnum INTEGER,
    to_room_vnum INTEGER,
    connection_status TEXT NOT NULL DEFAULT 'inferred_map_connection',
    provenance TEXT NOT NULL DEFAULT 'map_inferred',
    confidence REAL NOT NULL DEFAULT 0.45,
    UNIQUE(map_id, from_label, to_label, direction)
);
CREATE INDEX IF NOT EXISTS idx_ascii_conn_map_status ON ascii_map_connections(map_id, connection_status);

CREATE TABLE IF NOT EXISTS world_relationships (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    src_type TEXT NOT NULL,
    src_name TEXT NOT NULL,
    relation TEXT NOT NULL,
    dst_type TEXT NOT NULL,
    dst_name TEXT NOT NULL,
    conditions_json TEXT NOT NULL DEFAULT '{}',
    source_topic TEXT NOT NULL DEFAULT '',
    provenance TEXT NOT NULL DEFAULT 'documented',
    confidence REAL NOT NULL DEFAULT 0.75,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(src_type, src_name, relation, dst_type, dst_name, provenance)
);
CREATE INDEX IF NOT EXISTS idx_wrel_src ON world_relationships(LOWER(src_name), relation);
CREATE INDEX IF NOT EXISTS idx_wrel_dst ON world_relationships(LOWER(dst_name), relation);

CREATE TABLE IF NOT EXISTS command_capabilities (
    command_name TEXT PRIMARY KEY,
    syntax_json TEXT NOT NULL DEFAULT '[]',
    arguments_json TEXT NOT NULL DEFAULT '[]',
    requirements_json TEXT NOT NULL DEFAULT '[]',
    restrictions_json TEXT NOT NULL DEFAULT '[]',
    aliases_json TEXT NOT NULL DEFAULT '[]',
    known_responses_json TEXT NOT NULL DEFAULT '[]',
    help_keyword TEXT,
    help_sha256 TEXT,
    provenance TEXT NOT NULL DEFAULT 'documented',
    confidence REAL NOT NULL DEFAULT 0.75,
    verified_live INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS knowledge_contradictions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    entity_type TEXT NOT NULL,
    entity_name TEXT NOT NULL,
    field_name TEXT NOT NULL,
    claim_a_value TEXT NOT NULL,
    claim_a_provenance TEXT NOT NULL,
    claim_a_source TEXT NOT NULL DEFAULT '',
    claim_a_confidence REAL NOT NULL DEFAULT 0.5,
    claim_b_value TEXT NOT NULL,
    claim_b_provenance TEXT NOT NULL,
    claim_b_source TEXT NOT NULL DEFAULT '',
    claim_b_confidence REAL NOT NULL DEFAULT 0.5,
    status TEXT NOT NULL DEFAULT 'open',
    resolution_note TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(entity_type, entity_name, field_name, claim_a_value, claim_b_value)
);
CREATE INDEX IF NOT EXISTS idx_kcontra_entity ON knowledge_contradictions(entity_type, LOWER(entity_name), status);

-- Development-only direct Telnet research sessions, experiments, and phase transitions
CREATE TABLE IF NOT EXISTS research_sessions (
    session_id TEXT PRIMARY KEY,
    host TEXT NOT NULL,
    port INTEGER NOT NULL,
    char_name TEXT,
    phase TEXT NOT NULL DEFAULT 'dev_research',
    status TEXT NOT NULL DEFAULT 'connecting',
    disconnect_count INTEGER NOT NULL DEFAULT 0,
    reconnect_count INTEGER NOT NULL DEFAULT 0,
    commands_sent INTEGER NOT NULL DEFAULT 0,
    lines_received INTEGER NOT NULL DEFAULT 0,
    bytes_received INTEGER NOT NULL DEFAULT 0,
    hlist_acquired_count INTEGER NOT NULL DEFAULT 0,
    hlist_expected_total INTEGER NOT NULL DEFAULT 0,
    capture_id TEXT,
    last_error TEXT,
    started_at TEXT NOT NULL,
    authenticated_at TEXT,
    ended_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_research_sessions_status ON research_sessions(status, started_at);

CREATE TABLE IF NOT EXISTS research_experiments (
    experiment_id TEXT PRIMARY KEY,
    session_id TEXT REFERENCES research_sessions(session_id) ON DELETE SET NULL,
    title TEXT NOT NULL,
    hypothesis TEXT NOT NULL DEFAULT '',
    protocol_json TEXT NOT NULL DEFAULT '{}',
    variables_json TEXT NOT NULL DEFAULT '{}',
    commands_json TEXT NOT NULL DEFAULT '[]',
    raw_observations_json TEXT NOT NULL DEFAULT '[]',
    result_summary TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'running',
    provenance TEXT NOT NULL DEFAULT 'unverified',
    confidence REAL NOT NULL DEFAULT 0.0,
    uncertainty_notes TEXT NOT NULL DEFAULT '',
    validated_discoveries_json TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL,
    completed_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_research_exp_session ON research_experiments(session_id, status);

CREATE TABLE IF NOT EXISTS transport_phase_transitions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    from_phase TEXT NOT NULL,
    to_phase TEXT NOT NULL,
    reason TEXT NOT NULL DEFAULT '',
    telnet_disconnected INTEGER NOT NULL DEFAULT 0,
    mudlet_exclusive INTEGER NOT NULL DEFAULT 1,
    retained_help_topics INTEGER NOT NULL DEFAULT 0,
    retained_archive_rows INTEGER NOT NULL DEFAULT 0,
    retained_rooms INTEGER NOT NULL DEFAULT 0,
    retained_relationships INTEGER NOT NULL DEFAULT 0,
    retained_experiments INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);

-- Autonomous development-only research progression (isolated per character; shared world knowledge stays in rooms/world_*)
CREATE TABLE IF NOT EXISTS research_characters (
    char_key TEXT PRIMARY KEY,
    char_name TEXT NOT NULL,
    class_name TEXT NOT NULL DEFAULT '',
    race TEXT NOT NULL DEFAULT '',
    deity TEXT NOT NULL DEFAULT '',
    level INTEGER NOT NULL DEFAULT 1,
    target_level INTEGER NOT NULL DEFAULT 100,
    xp_cur INTEGER NOT NULL DEFAULT 0,
    xp_needed INTEGER NOT NULL DEFAULT 0,
    total_xp_gained INTEGER NOT NULL DEFAULT 0,
    total_kills INTEGER NOT NULL DEFAULT 0,
    total_deaths INTEGER NOT NULL DEFAULT 0,
    total_quests_completed INTEGER NOT NULL DEFAULT 0,
    rooms_discovered INTEGER NOT NULL DEFAULT 0,
    gear_score REAL NOT NULL DEFAULT 0.0,
    current_area TEXT NOT NULL DEFAULT '',
    current_room_key TEXT NOT NULL DEFAULT '',
    current_room_vnum INTEGER,
    current_objective TEXT NOT NULL DEFAULT '',
    hp_cur INTEGER,
    hp_max INTEGER,
    resource_cur INTEGER,
    resource_max INTEGER,
    resource_type TEXT NOT NULL DEFAULT 'mana',
    mv_cur INTEGER,
    mv_max INTEGER,
    train_points INTEGER NOT NULL DEFAULT 0,
    practice_points INTEGER NOT NULL DEFAULT 0,
    total_copper INTEGER NOT NULL DEFAULT 0,
    stats_json TEXT NOT NULL DEFAULT '{}',
    skills_json TEXT NOT NULL DEFAULT '{}',
    equipment_json TEXT NOT NULL DEFAULT '[]',
    inventory_json TEXT NOT NULL DEFAULT '[]',
    active_quests_json TEXT NOT NULL DEFAULT '[]',
    affects_json TEXT NOT NULL DEFAULT '[]',
    explored_rooms_json TEXT NOT NULL DEFAULT '[]',
    capabilities_json TEXT NOT NULL DEFAULT '{}',
    lessons_json TEXT NOT NULL DEFAULT '[]',
    status TEXT NOT NULL DEFAULT 'initialized',
    cycles_completed INTEGER NOT NULL DEFAULT 0,
    total_commands_sent INTEGER NOT NULL DEFAULT 0,
    last_session_id TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_res_chars_class_race ON research_characters(LOWER(class_name), LOWER(race), level DESC);

CREATE TABLE IF NOT EXISTS research_progression_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    char_key TEXT NOT NULL REFERENCES research_characters(char_key) ON DELETE CASCADE,
    session_id TEXT,
    cycle_num INTEGER NOT NULL,
    objective_kind TEXT NOT NULL,
    objective_target TEXT NOT NULL DEFAULT '',
    score REAL NOT NULL DEFAULT 0.0,
    rationale TEXT NOT NULL DEFAULT '',
    strategy_key TEXT NOT NULL DEFAULT '',
    level_before INTEGER,
    level_after INTEGER,
    xp_before INTEGER,
    xp_after INTEGER,
    xp_delta INTEGER NOT NULL DEFAULT 0,
    room_before TEXT,
    room_after TEXT,
    area_name TEXT NOT NULL DEFAULT '',
    commands_json TEXT NOT NULL DEFAULT '[]',
    outcome TEXT NOT NULL DEFAULT 'attempted',
    duration_sec REAL NOT NULL DEFAULT 0.0,
    state_diff_json TEXT NOT NULL DEFAULT '{}',
    raw_excerpt TEXT NOT NULL DEFAULT '',
    provenance TEXT NOT NULL DEFAULT 'unverified',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_res_prog_char_cycle ON research_progression_log(char_key, cycle_num DESC, id DESC);
CREATE INDEX IF NOT EXISTS idx_res_prog_strategy ON research_progression_log(char_key, strategy_key);

CREATE TABLE IF NOT EXISTS research_hypotheses (
    hypothesis_id TEXT PRIMARY KEY,
    char_key TEXT,
    entity_type TEXT NOT NULL,
    entity_name TEXT NOT NULL,
    field_name TEXT NOT NULL,
    statement TEXT NOT NULL,
    expected_value TEXT NOT NULL DEFAULT '',
    documented_value TEXT NOT NULL DEFAULT '',
    documented_source TEXT NOT NULL DEFAULT '',
    test_commands_json TEXT NOT NULL DEFAULT '[]',
    evidence_tier TEXT NOT NULL DEFAULT 'hypothesis',
    supporting_count INTEGER NOT NULL DEFAULT 0,
    contradicting_count INTEGER NOT NULL DEFAULT 0,
    inconclusive_count INTEGER NOT NULL DEFAULT 0,
    min_confirmations INTEGER NOT NULL DEFAULT 3,
    confidence REAL NOT NULL DEFAULT 0.0,
    observations_json TEXT NOT NULL DEFAULT '[]',
    contradiction_id INTEGER,
    uncertainty_notes TEXT NOT NULL DEFAULT '',
    resolution_note TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'open',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_res_hyp_status ON research_hypotheses(status, evidence_tier, updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_res_hyp_entity ON research_hypotheses(entity_type, LOWER(entity_name), field_name);

CREATE TABLE IF NOT EXISTS research_strategy_stats (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    char_key TEXT NOT NULL REFERENCES research_characters(char_key) ON DELETE CASCADE,
    class_race_key TEXT NOT NULL DEFAULT '',
    level_band TEXT NOT NULL DEFAULT '1-5',
    strategy_key TEXT NOT NULL,
    objective_kind TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    successes INTEGER NOT NULL DEFAULT 0,
    failures INTEGER NOT NULL DEFAULT 0,
    deaths INTEGER NOT NULL DEFAULT 0,
    total_xp_gained INTEGER NOT NULL DEFAULT 0,
    total_duration_sec REAL NOT NULL DEFAULT 0.0,
    avg_xp_per_min REAL NOT NULL DEFAULT 0.0,
    success_rate REAL NOT NULL DEFAULT 0.0,
    adaptive_score REAL NOT NULL DEFAULT 0.5,
    last_outcome TEXT NOT NULL DEFAULT '',
    last_lesson TEXT NOT NULL DEFAULT '',
    cooldown_until_iso TEXT,
    updated_at TEXT NOT NULL,
    UNIQUE(char_key, level_band, strategy_key)
);
CREATE INDEX IF NOT EXISTS idx_res_strat_char_band ON research_strategy_stats(char_key, level_band, adaptive_score DESC);

CREATE TABLE IF NOT EXISTS research_raw_observations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    char_key TEXT NOT NULL,
    session_id TEXT,
    category TEXT NOT NULL DEFAULT 'unclassified',
    command TEXT NOT NULL,
    room_key TEXT NOT NULL DEFAULT '',
    room_vnum INTEGER,
    area_name TEXT NOT NULL DEFAULT '',
    raw_ansi TEXT NOT NULL,
    plain_text TEXT NOT NULL,
    parsed_summary_json TEXT NOT NULL DEFAULT '{}',
    used_for_decision INTEGER NOT NULL DEFAULT 0,
    provenance TEXT NOT NULL DEFAULT 'live_observation',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_res_raw_char_cat ON research_raw_observations(char_key, category, id DESC);

CREATE TABLE IF NOT EXISTS research_character_creations (
    creation_id TEXT PRIMARY KEY,
    char_key TEXT NOT NULL UNIQUE,
    char_name TEXT NOT NULL,
    profile_id TEXT NOT NULL,
    sex TEXT NOT NULL DEFAULT 'M',
    chosen_class TEXT NOT NULL,
    chosen_race TEXT NOT NULL,
    chosen_alignment TEXT NOT NULL DEFAULT 'Neutral',
    optimization_reasoning TEXT NOT NULL DEFAULT '',
    evaluated_candidates_json TEXT NOT NULL DEFAULT '[]',
    stat_rolls_history_json TEXT NOT NULL DEFAULT '[]',
    accepted_stats_json TEXT NOT NULL DEFAULT '{}',
    state TEXT NOT NULL DEFAULT 'planned',
    rerolls_done INTEGER NOT NULL DEFAULT 0,
    last_prompt TEXT NOT NULL DEFAULT '',
    raw_transcript_json TEXT NOT NULL DEFAULT '[]',
    verified_score_json TEXT NOT NULL DEFAULT '{}',
    error_reason TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    completed_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_res_creation_state ON research_character_creations(state, updated_at DESC);

CREATE TABLE IF NOT EXISTS character_state_snapshots (
    char_key TEXT PRIMARY KEY,
    char_name TEXT NOT NULL,
    state_json TEXT NOT NULL DEFAULT '{}',
    bootstrap_steps_json TEXT NOT NULL DEFAULT '[]',
    equipped_gear_json TEXT NOT NULL DEFAULT '[]',
    consumables_json TEXT NOT NULL DEFAULT '[]',
    quests_json TEXT NOT NULL DEFAULT '[]',
    scoped_kv_json TEXT NOT NULL DEFAULT '{}',
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS help_claims (
    claim_id TEXT PRIMARY KEY,
    topic TEXT NOT NULL,
    entity_type TEXT NOT NULL,
    entity_name TEXT NOT NULL,
    category TEXT NOT NULL,
    predicate TEXT NOT NULL,
    claim_text TEXT NOT NULL,
    structured_json TEXT NOT NULL DEFAULT '{}',
    source_snippet TEXT NOT NULL,
    source_table TEXT NOT NULL DEFAULT 'help_topics',
    source_command TEXT NOT NULL DEFAULT '',
    source_sha256 TEXT,
    provenance TEXT NOT NULL DEFAULT 'documented_help',
    verification_status TEXT NOT NULL DEFAULT 'untested',
    confidence REAL NOT NULL DEFAULT 0.5,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_help_claims_topic_status ON help_claims(topic, verification_status);
CREATE INDEX IF NOT EXISTS idx_help_claims_entity ON help_claims(entity_type, entity_name, predicate);

CREATE TABLE IF NOT EXISTS mechanic_hypotheses (
    hypothesis_id TEXT PRIMARY KEY,
    char_key TEXT,
    entity_type TEXT NOT NULL,
    entity_name TEXT NOT NULL,
    field_name TEXT NOT NULL,
    statement TEXT NOT NULL,
    prediction TEXT NOT NULL DEFAULT '',
    variables_json TEXT NOT NULL DEFAULT '{}',
    controls_json TEXT NOT NULL DEFAULT '{}',
    expected_observation TEXT NOT NULL DEFAULT '',
    safety_requirements_json TEXT NOT NULL DEFAULT '{}',
    source_claim_id TEXT,
    undocumented INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'untested',
    confidence REAL NOT NULL DEFAULT 0.0,
    trial_count INTEGER NOT NULL DEFAULT 0,
    clean_trial_count INTEGER NOT NULL DEFAULT 0,
    confounded_trial_count INTEGER NOT NULL DEFAULT 0,
    control_count INTEGER NOT NULL DEFAULT 0,
    treatment_count INTEGER NOT NULL DEFAULT 0,
    mean_effect REAL,
    variance_effect REAL,
    stddev_effect REAL,
    uncertainty_bound REAL,
    context_summary_json TEXT NOT NULL DEFAULT '{}',
    resolution_note TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_mech_hyp_status ON mechanic_hypotheses(status, entity_type, entity_name);

CREATE TABLE IF NOT EXISTS experiment_protocols (
    protocol_id TEXT PRIMARY KEY,
    hypothesis_id TEXT,
    name TEXT NOT NULL,
    entity_type TEXT NOT NULL,
    entity_name TEXT NOT NULL,
    field_name TEXT NOT NULL,
    control_commands_json TEXT NOT NULL DEFAULT '[]',
    treatment_commands_json TEXT NOT NULL DEFAULT '[]',
    variables_json TEXT NOT NULL DEFAULT '{}',
    confound_checks_json TEXT NOT NULL DEFAULT '[]',
    safety_bounds_json TEXT NOT NULL DEFAULT '{}',
    min_clean_trials INTEGER NOT NULL DEFAULT 3,
    min_control_trials INTEGER NOT NULL DEFAULT 2,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_exp_proto_hyp ON experiment_protocols(hypothesis_id);

CREATE TABLE IF NOT EXISTS experiment_trials (
    trial_id TEXT PRIMARY KEY,
    protocol_id TEXT,
    hypothesis_id TEXT,
    char_key TEXT NOT NULL,
    trial_arm TEXT NOT NULL DEFAULT 'treatment',
    command TEXT NOT NULL,
    pre_state_json TEXT NOT NULL DEFAULT '{}',
    raw_response TEXT NOT NULL DEFAULT '',
    plain_response TEXT NOT NULL DEFAULT '',
    post_state_json TEXT NOT NULL DEFAULT '{}',
    delta_json TEXT NOT NULL DEFAULT '{}',
    observed_metric REAL,
    observed_label TEXT NOT NULL DEFAULT '',
    started_utc REAL NOT NULL,
    completed_utc REAL NOT NULL,
    elapsed_sec REAL NOT NULL,
    confounded INTEGER NOT NULL DEFAULT 0,
    confound_reasons_json TEXT NOT NULL DEFAULT '[]',
    context_key TEXT NOT NULL DEFAULT '',
    provenance TEXT NOT NULL DEFAULT 'live_observation',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_exp_trials_hyp_arm ON experiment_trials(hypothesis_id, trial_arm, confounded);

CREATE TABLE IF NOT EXISTS discovery_facts (
    fact_id TEXT PRIMARY KEY,
    entity_type TEXT NOT NULL,
    entity_name TEXT NOT NULL,
    field_name TEXT NOT NULL,
    context_key TEXT NOT NULL DEFAULT '',
    fact_value_json TEXT NOT NULL DEFAULT 'null',
    summary TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'untested',
    provenance TEXT NOT NULL DEFAULT 'documented_help',
    confidence REAL NOT NULL DEFAULT 0.0,
    sample_count INTEGER NOT NULL DEFAULT 0,
    clean_sample_count INTEGER NOT NULL DEFAULT 0,
    mean_val REAL,
    variance_val REAL,
    stddev_val REAL,
    uncertainty_low REAL,
    uncertainty_high REAL,
    context_conditions_json TEXT NOT NULL DEFAULT '{}',
    supporting_hypothesis_id TEXT,
    source_claim_id TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(entity_type, entity_name, field_name, context_key)
);
CREATE INDEX IF NOT EXISTS idx_disc_facts_lookup ON discovery_facts(entity_type, entity_name, field_name, status);

CREATE TABLE IF NOT EXISTS contradictions (
    contradiction_id INTEGER PRIMARY KEY AUTOINCREMENT,
    entity_type TEXT NOT NULL,
    entity_name TEXT NOT NULL,
    field_name TEXT NOT NULL,
    claim_id TEXT,
    hypothesis_id TEXT,
    documented_value TEXT NOT NULL,
    documented_source TEXT NOT NULL,
    documented_provenance TEXT NOT NULL,
    observed_value TEXT NOT NULL,
    observed_source TEXT NOT NULL,
    observed_provenance TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'open',
    severity REAL NOT NULL DEFAULT 0.5,
    notes TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_disc_contradictions_entity ON contradictions(entity_type, entity_name, field_name, status);

-- ── Cartobot Web World Knowledge & Map Reconciliation Tables ──
CREATE TABLE IF NOT EXISTS cartobot_snapshots (
    snapshot_id TEXT PRIMARY KEY,
    base_url TEXT NOT NULL,
    fetched_at_utc TEXT NOT NULL,
    source_state_ts TEXT,
    content_sha256 TEXT NOT NULL,
    etags_json TEXT NOT NULL DEFAULT '{}',
    stats_json TEXT NOT NULL DEFAULT '{}',
    status TEXT NOT NULL,
    error TEXT
);

CREATE TABLE IF NOT EXISTS cartobot_areas (
    area TEXT PRIMARY KEY,
    slug TEXT,
    vnum_min INTEGER,
    vnum_max INTEGER,
    room_count INTEGER NOT NULL DEFAULT 0,
    unexplored_exits INTEGER NOT NULL DEFAULT 0,
    danger_rooms INTEGER NOT NULL DEFAULT 0,
    status_text TEXT NOT NULL DEFAULT '',
    dot_url TEXT,
    html_url TEXT,
    snapshot_id TEXT,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS cartobot_rooms (
    vnum INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    area TEXT NOT NULL,
    area_slug TEXT,
    flags TEXT NOT NULL DEFAULT '',
    visits INTEGER NOT NULL DEFAULT 0,
    raw_exits TEXT NOT NULL DEFAULT '',
    snapshot_id TEXT,
    reconciled_status TEXT NOT NULL DEFAULT 'cartobot_only',
    reconciled_at_utc TEXT
);
CREATE INDEX IF NOT EXISTS idx_cartobot_rooms_area ON cartobot_rooms(area);

CREATE TABLE IF NOT EXISTS cartobot_exits (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    from_vnum INTEGER NOT NULL,
    direction TEXT NOT NULL,
    to_vnum INTEGER,
    is_locked INTEGER NOT NULL DEFAULT 0,
    is_incomplete INTEGER NOT NULL DEFAULT 0,
    raw_token TEXT,
    conflict_status TEXT NOT NULL DEFAULT 'unverified',
    local_verified INTEGER NOT NULL DEFAULT 0,
    last_verified_ts TEXT,
    UNIQUE(from_vnum, direction)
);
CREATE INDEX IF NOT EXISTS idx_cartobot_exits_from ON cartobot_exits(from_vnum);
CREATE INDEX IF NOT EXISTS idx_cartobot_exits_to ON cartobot_exits(to_vnum);

CREATE TABLE IF NOT EXISTS cartobot_mobs (
    mob_key TEXT PRIMARY KEY,
    mob_line TEXT NOT NULL,
    keyword TEXT,
    kill_level INTEGER,
    wins INTEGER NOT NULL DEFAULT 0,
    flees INTEGER NOT NULL DEFAULT 0,
    deaths INTEGER NOT NULL DEFAULT 0,
    notes TEXT NOT NULL DEFAULT '',
    guessed_areas_json TEXT NOT NULL DEFAULT '[]',
    snapshot_id TEXT,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS cartobot_items (
    item_key TEXT PRIMARY KEY,
    item_name TEXT NOT NULL,
    how_obtained TEXT,
    mob_source TEXT,
    area_name TEXT,
    room_vnum INTEGER,
    room_title TEXT,
    price_text TEXT,
    price_copper INTEGER,
    loot_count INTEGER,
    identified_text TEXT,
    structured_stats_json TEXT NOT NULL DEFAULT '{}',
    snapshot_id TEXT,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_cartobot_items_area ON cartobot_items(area_name);
CREATE INDEX IF NOT EXISTS idx_cartobot_items_vnum ON cartobot_items(room_vnum);

CREATE TABLE IF NOT EXISTS cartobot_passages (
    passage_key TEXT PRIMARY KEY,
    destination TEXT NOT NULL,
    price_text TEXT,
    npc_name TEXT,
    from_vnum INTEGER,
    taken_flag INTEGER NOT NULL DEFAULT 0,
    snapshot_id TEXT,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS cartobot_discrepancies (
    discrepancy_id TEXT PRIMARY KEY,
    category TEXT NOT NULL,
    vnum INTEGER,
    room_key TEXT,
    direction TEXT,
    local_value TEXT,
    cartobot_value TEXT,
    resolution_status TEXT NOT NULL DEFAULT 'open',
    evidence_raw TEXT,
    detected_at_utc TEXT NOT NULL,
    resolved_at_utc TEXT
);
CREATE INDEX IF NOT EXISTS idx_cartobot_discrep_vnum ON cartobot_discrepancies(vnum, resolution_status);

-- Domain-aware full-text search documents. These are built offline and queried at runtime.
CREATE TABLE IF NOT EXISTS squishums_search_documents (
    doc_key TEXT PRIMARY KEY,
    domain TEXT NOT NULL,
    source_table TEXT NOT NULL,
    source_record_id TEXT NOT NULL,
    title TEXT NOT NULL,
    body TEXT NOT NULL,
    provenance TEXT NOT NULL,
    confidence REAL NOT NULL DEFAULT 0.5,
    verification_status TEXT NOT NULL DEFAULT 'unverified',
    applicable_class TEXT,
    applicable_race TEXT,
    min_level INTEGER,
    max_level INTEGER,
    captured_at TEXT,
    metadata_json TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_search_docs_domain
    ON squishums_search_documents(domain, source_table);
CREATE TABLE IF NOT EXISTS squishums_query_templates (
    query_key TEXT PRIMARY KEY,
    description TEXT NOT NULL,
    sql_text TEXT NOT NULL,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

-- Character-scoped authoritative snapshots. Deltas deliberately do not infer cause.
CREATE TABLE IF NOT EXISTS character_inventory_snapshots (
    snapshot_id INTEGER PRIMARY KEY AUTOINCREMENT,
    character_key TEXT NOT NULL,
    character_name TEXT NOT NULL,
    snapshot_kind TEXT NOT NULL CHECK(snapshot_kind IN ('inventory','equipment')),
    observed_at_utc TEXT NOT NULL,
    evidence_source TEXT NOT NULL,
    response_sha256 TEXT NOT NULL,
    items_json TEXT NOT NULL,
    item_count INTEGER NOT NULL DEFAULT 0,
    UNIQUE(character_key, snapshot_kind, response_sha256)
);
CREATE INDEX IF NOT EXISTS idx_character_inventory_snapshots_latest
    ON character_inventory_snapshots(character_key, snapshot_kind, snapshot_id DESC);

CREATE TABLE IF NOT EXISTS character_inventory_events (
    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
    snapshot_id INTEGER NOT NULL,
    character_key TEXT NOT NULL,
    character_name TEXT NOT NULL,
    snapshot_kind TEXT NOT NULL CHECK(snapshot_kind IN ('inventory','equipment')),
    event_kind TEXT NOT NULL,
    item_name TEXT,
    quantity_delta INTEGER NOT NULL DEFAULT 0,
    observed_at_utc TEXT NOT NULL,
    evidence_source TEXT NOT NULL,
    response_sha256 TEXT NOT NULL,
    details_json TEXT NOT NULL DEFAULT '{}',
    FOREIGN KEY(snapshot_id) REFERENCES character_inventory_snapshots(snapshot_id)
);
CREATE INDEX IF NOT EXISTS idx_character_inventory_events_character
    ON character_inventory_events(character_key, event_id DESC);
"""

VALID_RUNTIME_PHASES: frozenset[str] = frozenset({"dev_research", "mudlet_gameplay"})
VALID_RESEARCH_EVIDENCE_PROVENANCES: frozenset[str] = frozenset(
    {"live_observation", "verified_mechanic", "unverified"}
)
VALID_EVIDENCE_TIERS: frozenset[str] = frozenset(
    {
        "hypothesis",
        "single_observation",
        "repeated_observation",
        "verified_mechanic",
        "contradicted",
        "inconclusive",
        "refuted",
    }
)
VALID_HYPOTHESIS_STATUSES: frozenset[str] = frozenset(
    {"open", "testing", "verified", "contradicted", "refuted", "inconclusive"}
)
VALID_DISCOVERY_STATUSES: frozenset[str] = frozenset(
    {"untested", "piloted", "validated", "refuted", "context-dependent"}
)
VALID_CLAIM_PROVENANCES: frozenset[str] = frozenset(
    {
        "documented_help",
        "inferred_from_help",
        "command_response",
        "player_supplied",
        "live_observation",
        "empirical_validated",
        "unverified",
    }
)
VALID_PROGRESSION_OUTCOMES: frozenset[str] = frozenset(
    {"attempted", "succeeded", "partial", "no_change", "failed", "blocked", "aborted"}
)
_VALID_RESEARCH_CHAR_STATUSES: frozenset[str] = frozenset(
    {"initialized", "active", "paused", "botstop", "completed_target", "transitioned_to_mudlet"}
)
_VALID_CREATION_STATES: frozenset[str] = frozenset(
    {
        "planned",
        "connecting",
        "name_submitted",
        "password_set",
        "sex_selected",
        "class_selected",
        "race_selected",
        "alignment_selected",
        "rolling_stats",
        "stats_accepted",
        "entering_world",
        "verifying",
        "interrupted",
        "completed",
        "failed",
        "aborted",
    }
)
_VALID_RESEARCH_SESSION_STATUSES: frozenset[str] = frozenset(
    {
        "connecting",
        "authenticating",
        "active",
        "reconnecting",
        "disconnected",
        "auth_failed",
        "config_missing",
        "network_unreachable",
        "botstop",
        "closed",
        "disabled_by_gameplay_mode",
    }
)
_VALID_RESEARCH_EXPERIMENT_STATUSES: frozenset[str] = frozenset(
    {"running", "completed", "aborted", "blocked", "failed"}
)

WORLD_INTEL_PROVENANCE_RANK: dict[str, int] = {
    "map_inferred": 1,
    "documented": 2,
    "player_observation": 3,
    "live_observation": 4,
    "verified_mechanic": 5,
}
WORLD_INTEL_CATEGORIES: frozenset[str] = frozenset(
    {
        "command",
        "syntax",
        "class",
        "race",
        "spell",
        "skill",
        "rule",
        "quest",
        "area",
        "map",
        "mob",
        "item",
        "shop",
        "travel_method",
        "mechanic",
    }
)
_VALID_HLIST_STATUSES: frozenset[str] = frozenset(
    {"pending", "captured", "refused", "immortal_only", "failed", "retry_scheduled"}
)

LIVE_DIAG_PROVENANCES: frozenset[str] = frozenset(
    {"documented", "observed", "inferred", "simulated", "locally_verified"}
)
LIVE_DIAG_EVIDENCE_SOURCES: frozenset[str] = frozenset(
    {
        "live_mud_response",
        "live_production_behavior",
        "captured_raw_replay",
        "offline_simulation",
        "unit_test",
    }
)
LIVE_EVIDENCE_SOURCES: frozenset[str] = frozenset(
    {"live_mud_response", "live_production_behavior"}
)
_VALID_DIAG_VERIF_OUTCOMES: frozenset[str] = frozenset(
    {"live_verified", "locally_verified", "unverified", "failed", "recurred"}
)


def inspect_sqlite_readonly(db_path: str | Path) -> dict[str, Any]:
    """Inspect an existing SQLite database strictly in read-only URI mode without creating or modifying files."""
    path = Path(db_path)
    if not path.exists():
        return {
            "exists": False,
            "ok": False,
            "status": "missing",
            "db_path": str(path),
            "error": "Database file does not exist.",
        }
    if not path.is_file():
        return {
            "exists": False,
            "ok": False,
            "status": "unavailable",
            "db_path": str(path),
            "error": "Database path is not a regular file.",
        }

    resolved = path.resolve()
    uri_base = resolved.as_uri()
    conn: Optional[sqlite3.Connection] = None
    open_mode = "uri_mode_ro"
    try:
        try:
            conn = sqlite3.connect(f"{uri_base}?mode=ro", uri=True, timeout=2.0)
        except sqlite3.Error:
            open_mode = "uri_mode_ro_immutable"
            conn = sqlite3.connect(f"{uri_base}?mode=ro&immutable=1", uri=True, timeout=2.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only = ON;")
        qc_row = conn.execute("PRAGMA quick_check").fetchone()
        qc = str(qc_row[0]) if qc_row else "unknown"
        if qc.lower() != "ok":
            return {
                "exists": True,
                "ok": False,
                "status": "corrupt",
                "db_path": str(path),
                "quick_check": qc,
                "open_mode": open_mode,
                "error": f"PRAGMA quick_check returned {qc!r}",
            }

        tables = {
            str(r["name"])
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }

        def _count(tbl: str) -> int:
            if tbl not in tables:
                return 0
            try:
                r = conn.execute(f'SELECT COUNT(*) FROM "{tbl}"').fetchone()
                return int(r[0]) if r else 0
            except sqlite3.Error:
                return 0

        def _get_kv(key: str) -> Any:
            if "bot_kv" not in tables:
                return None
            try:
                r = conn.execute("SELECT value_json FROM bot_kv WHERE key = ?", (key,)).fetchone()
                return json.loads(r[0]) if r and r[0] is not None else None
            except Exception:
                return None

        char_state: Optional[dict[str, Any]] = None
        if "character_state" in tables:
            try:
                r = conn.execute(
                    "SELECT char_name, level, class_name, race, room_vnum, room_title, room_area, "
                    "hp_cur, hp_max, mv_cur, mv_max, total_copper, updated_at "
                    "FROM character_state WHERE id = 1"
                ).fetchone()
                if r:
                    char_state = dict(r)
            except sqlite3.Error:
                char_state = None

        research_chars: list[dict[str, Any]] = []
        if "research_characters" in tables:
            try:
                rows = conn.execute(
                    "SELECT char_name, race, class_name, level, total_xp_gained, cycles_completed, "
                    "total_kills, current_area, current_room_vnum, status, updated_at "
                    "FROM research_characters ORDER BY updated_at DESC LIMIT 10"
                ).fetchall()
                research_chars = [dict(r) for r in rows]
            except sqlite3.Error:
                research_chars = []

        return {
            "exists": True,
            "ok": True,
            "status": "ok",
            "db_path": str(path),
            "size_bytes": int(resolved.stat().st_size),
            "quick_check": qc,
            "open_mode": open_mode,
            "mudlet_gameplay_locked": bool(_get_kv("mudlet_gameplay_locked")),
            "kill_switch_active": _get_kv("kill_switch_active"),
            "counts": {
                "cartobot_areas": _count("cartobot_areas"),
                "cartobot_rooms": _count("cartobot_rooms"),
                "cartobot_exits": _count("cartobot_exits"),
                "cartobot_mobs": _count("cartobot_mobs"),
                "cartobot_items": _count("cartobot_items"),
                "cartobot_discrepancies": _count("cartobot_discrepancies"),
                "knowledge_claims": _count("knowledge_claims"),
                "hlist_entries": _count("help_entry_archive"),
                "research_experiments": _count("research_experiments"),
                "command_log": _count("command_log"),
                "rooms": _count("rooms"),
            },
            "character_state": char_state,
            "research_characters": research_chars,
        }
    except sqlite3.Error as exc:
        return {
            "exists": True,
            "ok": False,
            "status": "corrupt",
            "db_path": str(path),
            "open_mode": open_mode,
            "error": f"SQLite error: {exc}",
        }
    except OSError as exc:
        return {
            "exists": True,
            "ok": False,
            "status": "unavailable",
            "db_path": str(path),
            "error": f"OS error: {exc}",
        }
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


class BotDatabase:
    def __init__(
        self,
        db_path: str | Path,
        *,
        wall_clock: Optional[Callable[[], float]] = None,
        require_existing: bool = False,
        verify_integrity: bool = False,
        initialize_schema: bool = True,
    ) -> None:
        self.db_path = str(db_path)
        self._wall_clock = wall_clock
        is_memory = self.db_path == ":memory:" or self.db_path.startswith("file::memory:")
        if require_existing and not is_memory:
            p = Path(self.db_path)
            if not p.exists() or not p.is_file():
                raise FileNotFoundError(f"Required existing database not found: {self.db_path}")
        self.conn = sqlite3.connect(self.db_path)
        self.conn.row_factory = sqlite3.Row
        if verify_integrity and not is_memory:
            qc_row = self.conn.execute("PRAGMA quick_check").fetchone()
            qc = str(qc_row[0]) if qc_row else "unknown"
            if qc.lower() != "ok":
                self.conn.close()
                raise sqlite3.DatabaseError(f"SQLite integrity check failed ({qc!r}) for {self.db_path}")
        self._edges_version: int = 0
        self._verified_edges_cache: Optional[
            tuple[int, dict[str, list[dict[str, Any]]], dict[str, dict[str, Any]]]
        ] = None
        self._unified_edges_cache: dict[
            tuple[bool, bool],
            tuple[int, dict[str, list[dict[str, Any]]], dict[str, dict[str, Any]]],
        ] = {}
        pre_existing_tables = {
            row["name"]
            for row in self.conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        had_mob_encounters = "mob_encounters" in pre_existing_tables
        if not initialize_schema:
            required_tables = set(re.findall(
                r"CREATE TABLE IF NOT EXISTS\s+([A-Za-z0-9_]+)",
                SCHEMA_SQL,
                flags=re.IGNORECASE,
            ))
            missing_tables = sorted(required_tables - pre_existing_tables)
            if missing_tables:
                self.conn.close()
                raise sqlite3.DatabaseError(
                    "Existing database schema is incomplete; refusing to create, migrate, seed or clean it: "
                    + ", ".join(missing_tables[:30])
                )
            # Strict production mode is deliberately non-provisioning: no DDL,
            # migrations, default-data seeds, FTS rebuilds, cleanup or commits.
        else:
            self.conn.executescript(SCHEMA_SQL)
            self._migrate_character_state_columns()
            self._migrate_skills_columns()
            self._migrate_character_skills_columns()
            self._migrate_unknown_lines_columns()
            self._migrate_areas_columns()
            self._migrate_rooms_columns()
            self._migrate_room_exits_columns()
            self._migrate_quests_columns()
            self._migrate_mobs_columns()
            self._migrate_items_columns()
            self._migrate_consumables_columns()
            self._migrate_shop_items_columns()
            self._migrate_mob_encounters_columns()
            self._migrate_mob_spawns_columns()
            self._migrate_character_xp_metrics()
            self._migrate_character_progression_metrics()
            self._migrate_character_combat_history()
            self._migrate_knowledge_tables()
            self._migrate_discovery_tables()
            self._ensure_search_fts()
            self._ensure_singleton_state()
            self._seed_food_items()
            self._seed_process_lessons()
            if pre_existing_tables and not had_mob_encounters:
                self._migrate_legacy_combat_to_encounters()
            self.cleanup_polluted_records()
            self.conn.commit()

    def _ensure_search_fts(self) -> None:
        """Ensure the content-linked FTS index exists; rows are rebuilt by offline tooling."""
        try:
            self.conn.execute(
                """
                CREATE VIRTUAL TABLE IF NOT EXISTS squishums_search_fts USING fts5(
                    title,
                    body,
                    domain,
                    provenance,
                    content='squishums_search_documents',
                    content_rowid='rowid'
                )
                """
            )
        except sqlite3.Error:
            # SQLite builds without FTS5 still retain searchable domain documents
            # and use KnowledgeRepository's LIKE fallback.
            pass

    def record_damage_verb_observation(
        self,
        *,
        raw_line: str,
        plain_text: str,
        verb: str,
        direction: str = "incoming",
        attack: Optional[str] = None,
        severity_tier: Optional[int] = None,
        explicit_amount: Optional[int] = None,
        attributed_hp_loss: Optional[int] = None,
        hp_before: Optional[int] = None,
        hp_after: Optional[int] = None,
        hp_max: Optional[int] = None,
        attributable: bool = False,
        attribution_source: str = "confounded",
        confounded: bool = False,
        confound_reason: Optional[str] = None,
        mob_name: Optional[str] = None,
        mob_level: Optional[int] = None,
        player_level: Optional[int] = None,
        player_class: Optional[str] = None,
        armor: Optional[int] = None,
        weapon_type: Optional[str] = None,
        encounter_id: Optional[int] = None,
        encounter_uid: Optional[str] = None,
        round_id: Optional[int] = None,
        round_num: Optional[int] = None,
        provenance: str = "live_mud",
        utc_epoch: Optional[float] = None,
        commit: bool = True,
    ) -> int:
        """Persist raw damage-verb observation and update empirical stats ONLY on clean attribution."""
        import math as _math

        eff_epoch = valid_utc_epoch(utc_epoch) or self._now_utc()
        dir_clean = str(direction or "incoming").strip().lower()
        if dir_clean not in ("incoming", "outgoing"):
            dir_clean = "incoming"
        verb_clean = str(verb or "unknown").strip().lower() or "unknown"
        norm_mob: Optional[str] = None
        if mob_name and str(mob_name).strip():
            norm_mob, _, _ = normalize_mob_identity(mob_name)
        is_attr = bool(
            attributable
            and not confounded
            and attributed_hp_loss is not None
            and int(attributed_hp_loss) >= 0
        )
        attr_val = int(attributed_hp_loss) if (attributed_hp_loss is not None) else None
        now_iso = utc_now_iso()
        cur = self.conn.execute(
            """
            INSERT INTO damage_verb_observations (
                encounter_id, encounter_uid, round_id, round_num, utc_epoch,
                direction, raw_line, plain_text, verb, attack, severity_tier,
                explicit_amount, attributed_hp_loss, hp_before, hp_after, hp_max,
                attributable, attribution_source, confounded, confound_reason,
                mob_name, norm_mob_name, mob_level, player_level, player_class,
                armor, weapon_type, provenance, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                int(encounter_id) if encounter_id is not None else None,
                str(encounter_uid) if encounter_uid else None,
                int(round_id) if round_id is not None else None,
                int(round_num) if round_num is not None else None,
                float(eff_epoch),
                dir_clean,
                str(raw_line or ""),
                str(plain_text or ""),
                verb_clean,
                str(attack).strip() if attack else None,
                int(severity_tier) if severity_tier is not None else None,
                int(explicit_amount) if explicit_amount is not None else None,
                attr_val if is_attr else None,
                int(hp_before) if hp_before is not None else None,
                int(hp_after) if hp_after is not None else None,
                int(hp_max) if hp_max is not None else None,
                1 if is_attr else 0,
                str(attribution_source or ("unconfounded" if is_attr else "confounded")),
                1 if confounded else 0,
                str(confound_reason).strip() if confound_reason else None,
                str(mob_name).strip() if mob_name else None,
                norm_mob,
                int(mob_level) if mob_level is not None else None,
                int(player_level) if player_level is not None else None,
                str(player_class).strip() if player_class else None,
                int(armor) if armor is not None else None,
                str(weapon_type).strip() if weapon_type else None,
                str(provenance or "live_mud").strip().lower(),
                now_iso,
            ),
        )

        verb_key = f"{dir_clean}::{verb_clean}"
        prev = self.conn.execute(
            "SELECT * FROM damage_verb_stats WHERE verb_key = ?",
            (verb_key,),
        ).fetchone()
        if prev is None:
            sample_cnt = 1
            clean_cnt = 1 if is_attr else 0
            conf_cnt = 0 if is_attr else 1
            min_d = attr_val if is_attr else None
            max_d = attr_val if is_attr else None
            mean_d = float(attr_val) if is_attr and attr_val is not None else 0.0
            m2_d = 0.0
            var_d = 0.0
            std_d = 0.0
            sev_val = int(severity_tier) if severity_tier is not None else None
        else:
            sample_cnt = int(prev["sample_count"] or 0) + 1
            clean_cnt = int(prev["clean_sample_count"] or 0) + (1 if is_attr else 0)
            conf_cnt = int(prev["confounded_sample_count"] or 0) + (0 if is_attr else 1)
            min_d = prev["min_dmg"]
            max_d = prev["max_dmg"]
            mean_d = float(prev["mean_dmg"] or 0.0)
            m2_d = float(prev["m2_dmg"] or 0.0)
            var_d = float(prev["variance_dmg"] or 0.0)
            std_d = float(prev["stddev_dmg"] or 0.0)
            sev_val = prev["severity_tier"] if prev["severity_tier"] is not None else (
                int(severity_tier) if severity_tier is not None else None
            )
            if is_attr and attr_val is not None:
                min_d = attr_val if min_d is None else min(int(min_d), attr_val)
                max_d = attr_val if max_d is None else max(int(max_d), attr_val)
                delta = float(attr_val) - mean_d
                mean_d = mean_d + (delta / float(clean_cnt))
                delta2 = float(attr_val) - mean_d
                m2_d = m2_d + delta * delta2
                var_d = (m2_d / float(clean_cnt - 1)) if clean_cnt > 1 else 0.0
                std_d = _math.sqrt(max(0.0, var_d))

        conf = min(0.99, round(clean_cnt / float(clean_cnt + 4), 4)) if clean_cnt > 0 else 0.0
        self.conn.execute(
            """
            INSERT INTO damage_verb_stats (
                verb_key, direction, verb, severity_tier,
                sample_count, clean_sample_count, confounded_sample_count,
                min_dmg, max_dmg, mean_dmg, m2_dmg, variance_dmg, stddev_dmg,
                confidence, provenance, last_seen_utc, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(verb_key) DO UPDATE SET
                severity_tier = COALESCE(damage_verb_stats.severity_tier, excluded.severity_tier),
                sample_count = excluded.sample_count,
                clean_sample_count = excluded.clean_sample_count,
                confounded_sample_count = excluded.confounded_sample_count,
                min_dmg = excluded.min_dmg,
                max_dmg = excluded.max_dmg,
                mean_dmg = excluded.mean_dmg,
                m2_dmg = excluded.m2_dmg,
                variance_dmg = excluded.variance_dmg,
                stddev_dmg = excluded.stddev_dmg,
                confidence = excluded.confidence,
                provenance = excluded.provenance,
                last_seen_utc = excluded.last_seen_utc,
                updated_at = excluded.updated_at
            """,
            (
                verb_key,
                dir_clean,
                verb_clean,
                sev_val,
                sample_cnt,
                clean_cnt,
                conf_cnt,
                min_d,
                max_d,
                round(mean_d, 4),
                round(m2_d, 4),
                round(var_d, 4),
                round(std_d, 4),
                conf,
                "empirical" if clean_cnt > 0 else str(provenance or "unverified"),
                float(eff_epoch),
                now_iso,
            ),
        )
        if commit:
            self.conn.commit()
        return int(cur.lastrowid)

    def get_damage_verb_stats(
        self,
        verb: Optional[str] = None,
        *,
        direction: Optional[str] = None,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if verb:
            clauses.append("LOWER(verb) = LOWER(?)")
            params.append(verb.strip())
        if direction:
            clauses.append("LOWER(direction) = LOWER(?)")
            params.append(direction.strip())
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = self.conn.execute(
            f"SELECT * FROM damage_verb_stats {where} ORDER BY clean_sample_count DESC, sample_count DESC, verb ASC",
            tuple(params),
        ).fetchall()
        return [dict(r) for r in rows]

    def get_damage_verb_observations(
        self,
        verb: Optional[str] = None,
        *,
        direction: Optional[str] = None,
        attributable_only: bool = False,
        mob_name: Optional[str] = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if verb:
            clauses.append("LOWER(verb) = LOWER(?)")
            params.append(verb.strip())
        if direction:
            clauses.append("LOWER(direction) = LOWER(?)")
            params.append(direction.strip())
        if attributable_only:
            clauses.append("attributable = 1")
        if mob_name:
            norm_m, _, _ = normalize_mob_identity(mob_name)
            clauses.append("norm_mob_name = ?")
            params.append(norm_m)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = self.conn.execute(
            f"SELECT * FROM damage_verb_observations {where} ORDER BY utc_epoch DESC, id DESC LIMIT ?",
            tuple(params + [max(1, int(limit))]),
        ).fetchall()
        return [dict(r) for r in rows]

    def _now_utc(self) -> float:
        if self._wall_clock is not None:
            return float(self._wall_clock())
        return time.time()

    def _migrate_skills_columns(self) -> None:
        existing = {
            row["name"]
            for row in self.conn.execute("PRAGMA table_info(skills)").fetchall()
        }
        if "min_pos" not in existing:
            self.conn.execute("ALTER TABLE skills ADD COLUMN min_pos TEXT")
        if "required_style" not in existing:
            self.conn.execute("ALTER TABLE skills ADD COLUMN required_style TEXT")

    def _migrate_character_skills_columns(self) -> None:
        existing = {
            row["name"]
            for row in self.conn.execute("PRAGMA table_info(character_skills)").fetchall()
        }
        if "trainer_capped" not in existing:
            self.conn.execute(
                "ALTER TABLE character_skills ADD COLUMN trainer_capped INTEGER NOT NULL DEFAULT 0"
            )
        if "trainer_cap_pct" not in existing:
            self.conn.execute(
                "ALTER TABLE character_skills ADD COLUMN trainer_cap_pct INTEGER"
            )
        if "practice_verified" not in existing:
            self.conn.execute(
                "ALTER TABLE character_skills ADD COLUMN practice_verified INTEGER NOT NULL DEFAULT 0"
            )
        if "last_practiced_at" not in existing:
            self.conn.execute(
                "ALTER TABLE character_skills ADD COLUMN last_practiced_at TEXT"
            )
        if "last_verified_at" not in existing:
            self.conn.execute(
                "ALTER TABLE character_skills ADD COLUMN last_verified_at TEXT"
            )
        if "practice_failed_reason" not in existing:
            self.conn.execute(
                "ALTER TABLE character_skills ADD COLUMN practice_failed_reason TEXT"
            )
        if "deferred_until_utc" not in existing:
            self.conn.execute(
                "ALTER TABLE character_skills ADD COLUMN deferred_until_utc REAL"
            )
        if "min_pos" not in existing:
            self.conn.execute(
                "ALTER TABLE character_skills ADD COLUMN min_pos TEXT"
            )
        if "required_style" not in existing:
            self.conn.execute(
                "ALTER TABLE character_skills ADD COLUMN required_style TEXT"
            )

    def _migrate_shop_items_columns(self) -> None:
        existing = {
            row["name"]
            for row in self.conn.execute("PRAGMA table_info(shop_items)").fetchall()
        }
        if "charisma_seen" not in existing:
            self.conn.execute("ALTER TABLE shop_items ADD COLUMN charisma_seen INTEGER")

    def _migrate_unknown_lines_columns(self) -> None:
        existing = {
            row["name"]
            for row in self.conn.execute("PRAGMA table_info(unknown_lines)").fetchall()
        }
        if "norm_text" not in existing:
            self.conn.execute("ALTER TABLE unknown_lines ADD COLUMN norm_text TEXT")
        if "seen_count" not in existing:
            self.conn.execute("ALTER TABLE unknown_lines ADD COLUMN seen_count INTEGER NOT NULL DEFAULT 1")
        if "first_seen" not in existing:
            self.conn.execute("ALTER TABLE unknown_lines ADD COLUMN first_seen TEXT")
        if "last_seen" not in existing:
            self.conn.execute("ALTER TABLE unknown_lines ADD COLUMN last_seen TEXT")
        self.conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_unknown_lines_norm ON unknown_lines(norm_text)"
        )
        null_rows = self.conn.execute(
            "SELECT id, plain_text, ts FROM unknown_lines WHERE norm_text IS NULL OR first_seen IS NULL OR last_seen IS NULL"
        ).fetchall()
        for r in null_rows:
            self.conn.execute(
                "UPDATE unknown_lines SET norm_text = COALESCE(norm_text, ?), first_seen = COALESCE(first_seen, ?), last_seen = COALESCE(last_seen, ?) WHERE id = ?",
                (normalize_unknown_line(r["plain_text"]), r["ts"], r["ts"], r["id"]),
            )

    def _migrate_consumables_columns(self) -> None:
        existing = {
            row["name"]
            for row in self.conn.execute("PRAGMA table_info(consumables)").fetchall()
        }
        migrations = (
            ("kind", "TEXT"),
            ("effect_text", "TEXT"),
            ("source_type", "TEXT"),
            ("source_name", "TEXT"),
            ("source_room_key", "TEXT"),
            ("price", "INTEGER"),
            ("uses", "INTEGER NOT NULL DEFAULT 1"),
            ("item_level", "INTEGER"),
            ("order_only", "INTEGER NOT NULL DEFAULT 0"),
            ("needs_verification", "INTEGER NOT NULL DEFAULT 0"),
            ("use_verb", "TEXT"),
            ("requires_drop", "INTEGER NOT NULL DEFAULT 0"),
            ("last_verified", "TEXT"),
        )
        for col, col_def in migrations:
            if col not in existing:
                self.conn.execute(f"ALTER TABLE consumables ADD COLUMN {col} {col_def}")

    def _migrate_items_columns(self) -> None:
        existing = {
            row["name"]
            for row in self.conn.execute("PRAGMA table_info(items)").fetchall()
        }
        migrations = (
            ("origin_mob", "TEXT"),
            ("origin_room_key", "TEXT"),
            ("source", "TEXT"),
            ("times_seen", "INTEGER NOT NULL DEFAULT 1"),
            ("spells_line", "TEXT"),
            ("seen_char_class", "TEXT"),
            ("seen_char_level", "INTEGER"),
            ("needs_review", "INTEGER NOT NULL DEFAULT 0"),
            ("review_reason", "TEXT"),
        )
        for col, col_def in migrations:
            if col not in existing:
                self.conn.execute(f"ALTER TABLE items ADD COLUMN {col} {col_def}")

    def _migrate_mobs_columns(self) -> None:
        existing = {
            row["name"]
            for row in self.conn.execute("PRAGMA table_info(mobs)").fetchall()
        }
        migrations = (
            ("mob_level", "INTEGER"),
            ("equipment_inspected", "INTEGER NOT NULL DEFAULT 0"),
            ("kill_level", "INTEGER"),
            ("mauled_count", "INTEGER NOT NULL DEFAULT 0"),
            ("last_mauled_ts", "REAL"),
            ("wins_count", "INTEGER NOT NULL DEFAULT 0"),
            ("flees_count", "INTEGER NOT NULL DEFAULT 0"),
            ("deaths_count", "INTEGER NOT NULL DEFAULT 0"),
        )
        for col, col_def in migrations:
            if col not in existing:
                self.conn.execute(f"ALTER TABLE mobs ADD COLUMN {col} {col_def}")

    def _migrate_areas_columns(self) -> None:
        existing = {
            row["name"]
            for row in self.conn.execute("PRAGMA table_info(areas)").fetchall()
        }
        migrations = (
            ("aggression_risk", "TEXT NOT NULL DEFAULT 'unknown'"),
            ("recall_policy", "TEXT NOT NULL DEFAULT 'unknown'"),
            ("escape_behavior", "TEXT NOT NULL DEFAULT 'unknown'"),
            ("verified_escape_methods_json", "TEXT NOT NULL DEFAULT '[]'"),
            ("safe_return_route_json", "TEXT NOT NULL DEFAULT '[]'"),
            ("entry_restrictions_json", "TEXT NOT NULL DEFAULT '{}'"),
            ("exploration_status", "TEXT NOT NULL DEFAULT 'unexplored'"),
            ("quarantined_until_utc", "REAL"),
            ("quarantine_reason", "TEXT"),
            ("deaths_recent_count", "INTEGER NOT NULL DEFAULT 0"),
            ("profitability_score", "REAL NOT NULL DEFAULT 0.0"),
            ("worn_out_until_utc", "REAL"),
            ("vnum_min", "INTEGER"),
            ("vnum_max", "INTEGER"),
            ("cartobot_room_count", "INTEGER"),
            ("cartobot_unexplored_exits", "INTEGER"),
            ("cartobot_danger_rooms", "INTEGER"),
            ("provenance", "TEXT NOT NULL DEFAULT 'local'"),
        )
        for col, col_def in migrations:
            if col not in existing:
                self.conn.execute(f"ALTER TABLE areas ADD COLUMN {col} {col_def}")

    def _migrate_rooms_columns(self) -> None:
        existing = {
            row["name"]
            for row in self.conn.execute("PRAGMA table_info(rooms)").fetchall()
        }
        migrations = (
            ("is_quest_hub", "INTEGER NOT NULL DEFAULT 0"),
            ("aggro_on_entry", "INTEGER NOT NULL DEFAULT 0"),
            ("aggro_mob_name", "TEXT"),
            ("aggro_mob_level", "INTEGER"),
            ("is_synthetic_vnum", "INTEGER NOT NULL DEFAULT 0"),
            ("is_trap_pocket", "INTEGER NOT NULL DEFAULT 0"),
            ("trap_escape_cmd", "TEXT"),
            ("is_hub_room", "INTEGER NOT NULL DEFAULT 0"),
            ("quarantined_until_utc", "REAL"),
            ("quarantine_reason", "TEXT"),
            ("provenance", "TEXT NOT NULL DEFAULT 'live_observation'"),
            ("verification_status", "TEXT NOT NULL DEFAULT 'verified'"),
            ("cartobot_flags", "TEXT"),
            ("cartobot_visits", "INTEGER"),
        )
        for col, col_def in migrations:
            if col not in existing:
                self.conn.execute(f"ALTER TABLE rooms ADD COLUMN {col} {col_def}")

    def _migrate_room_exits_columns(self) -> None:
        existing = {
            row["name"]
            for row in self.conn.execute("PRAGMA table_info(room_exits)").fetchall()
        }
        migrations = (
            ("failure_category", "TEXT"),
            ("failure_reason", "TEXT"),
            ("failure_evidence", "TEXT"),
            ("failure_ts_utc", "REAL"),
            ("failure_cooldown_until_utc", "REAL"),
            ("failure_count", "INTEGER NOT NULL DEFAULT 0"),
            ("is_permanent", "INTEGER NOT NULL DEFAULT 0"),
            ("required_condition_json", "TEXT"),
            ("failure_context_json", "TEXT"),
            ("last_probe_ts_utc", "REAL"),
            ("walked_count", "INTEGER NOT NULL DEFAULT 0"),
            ("mismatch_confirm_count", "INTEGER NOT NULL DEFAULT 0"),
            ("pending_mismatch_to_key", "TEXT"),
            ("silent_refusal_count", "INTEGER NOT NULL DEFAULT 0"),
            ("one_way", "INTEGER NOT NULL DEFAULT 0"),
            ("climb_skill", "INTEGER NOT NULL DEFAULT 0"),
            ("requires_fly", "INTEGER NOT NULL DEFAULT 0"),
            ("provenance", "TEXT NOT NULL DEFAULT 'live_observation'"),
            ("verification_status", "TEXT NOT NULL DEFAULT 'verified'"),
            ("cartobot_to_vnum", "INTEGER"),
            ("cartobot_locked", "INTEGER NOT NULL DEFAULT 0"),
        )
        for col, col_def in migrations:
            if col not in existing:
                self.conn.execute(f"ALTER TABLE room_exits ADD COLUMN {col} {col_def}")
        self.conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_room_exits_failure ON room_exits(failure_category, is_permanent, blocked_reason)"
        )
        # Backfill legacy rows with blocked_reason or is_locked safely without marking legacy ambiguous failures permanent
        legacy_rows = self.conn.execute(
            """
            SELECT id, blocked_reason, is_locked, is_closed
            FROM room_exits
            WHERE failure_category IS NULL AND (blocked_reason IS NOT NULL OR is_locked = 1)
            """
        ).fetchall()
        if legacy_rows:
            now_utc = self._now_utc()
            for r in legacy_rows:
                raw_reason = str(r["blocked_reason"] or ("is_locked" if r["is_locked"] else ""))
                info = classify_exit_failure(raw_reason, fallback_outcome="unknown_failure")
                is_perm = 1 if info["is_permanent"] else 0
                cd_sec = float(info.get("default_cooldown_sec") or 0.0)
                cd_until = (now_utc + cd_sec) if (not is_perm and cd_sec > 0) else None
                self.conn.execute(
                    """
                    UPDATE room_exits SET
                        failure_category = ?,
                        failure_reason = ?,
                        failure_evidence = COALESCE(failure_evidence, ?),
                        failure_ts_utc = COALESCE(failure_ts_utc, ?),
                        failure_cooldown_until_utc = COALESCE(failure_cooldown_until_utc, ?),
                        failure_count = CASE WHEN failure_count > 0 THEN failure_count ELSE 1 END,
                        is_permanent = ?,
                        required_condition_json = COALESCE(required_condition_json, ?)
                    WHERE id = ?
                    """,
                    (
                        info["category"],
                        raw_reason or info["reason"],
                        raw_reason or info["evidence"],
                        now_utc,
                        cd_until,
                        is_perm,
                        json.dumps(info.get("required_condition") or {}),
                        r["id"],
                    ),
                )

    def _migrate_character_xp_metrics(self) -> None:
        """Add character/level provenance to XP and performance measurements."""
        migrations = {
            "kill_history": (
                ("char_key", "TEXT"),
                ("player_level", "INTEGER"),
                ("class_key", "TEXT"),
            ),
            "perf_metrics": (
                ("char_key", "TEXT"),
                ("class_key", "TEXT"),
            ),
        }
        for table, columns in migrations.items():
            existing = {
                row["name"]
                for row in self.conn.execute(f"PRAGMA table_info({table})").fetchall()
            }
            for column, definition in columns:
                if column not in existing:
                    self.conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")
        self.conn.execute(
            """
            CREATE TABLE IF NOT EXISTS mob_xp_baselines_by_character (
                mob_name TEXT NOT NULL,
                char_key TEXT NOT NULL,
                player_level INTEGER NOT NULL,
                avg_xp REAL NOT NULL,
                samples INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (mob_name, char_key, player_level)
            )
            """
        )
        self.conn.execute(
            """
            CREATE TABLE IF NOT EXISTS mob_xp_baselines_by_character_class (
                mob_name TEXT NOT NULL,
                char_key TEXT NOT NULL,
                class_key TEXT NOT NULL,
                player_level INTEGER NOT NULL,
                avg_xp REAL NOT NULL,
                samples INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (mob_name, char_key, class_key, player_level)
            )
            """
        )
        self.conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_kill_history_character_level "
            "ON kill_history(char_key, player_level, id)"
        )
        self.conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_kill_history_character_class_level "
            "ON kill_history(char_key, class_key, player_level, id)"
        )
        self.conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_perf_metrics_character_class "
            "ON perf_metrics(char_key, class_key, metric_type, area)"
        )

    def _migrate_character_progression_metrics(self) -> None:
        """Keep combat, quest, zone, level-curve and learning records character-local."""
        farm_columns = {
            row["name"] for row in self.conn.execute("PRAGMA table_info(farm_stats)").fetchall()
        }
        if "char_key" not in farm_columns:
            self.conn.execute("ALTER TABLE farm_stats ADD COLUMN char_key TEXT")
        if "class_key" not in farm_columns:
            self.conn.execute("ALTER TABLE farm_stats ADD COLUMN class_key TEXT")
        self.conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_farm_stats_character_class ON farm_stats(char_key, class_key, mob_name, id)"
        )
        for table in ("combat_logs", "quest_completion_logs", "learning_snapshots"):
            existing = {
                row["name"] for row in self.conn.execute(f"PRAGMA table_info({table})").fetchall()
            }
            if "char_key" not in existing:
                self.conn.execute(f"ALTER TABLE {table} ADD COLUMN char_key TEXT")
            if "class_key" not in existing:
                self.conn.execute(f"ALTER TABLE {table} ADD COLUMN class_key TEXT")
        # Variety-cycle observations are class-specific learning history too.
        existing = {
            row["name"] for row in self.conn.execute("PRAGMA table_info(variety_cycles)").fetchall()
        }
        if "char_key" not in existing:
            self.conn.execute("ALTER TABLE variety_cycles ADD COLUMN char_key TEXT")
        if "class_key" not in existing:
            self.conn.execute("ALTER TABLE variety_cycles ADD COLUMN class_key TEXT")
        self.conn.execute(
            """
            CREATE TABLE IF NOT EXISTS zone_metrics_by_character (
                char_key TEXT NOT NULL,
                area TEXT NOT NULL,
                kills INTEGER NOT NULL DEFAULT 0,
                deaths INTEGER NOT NULL DEFAULT 0,
                total_xp INTEGER NOT NULL DEFAULT 0,
                total_time_sec REAL NOT NULL DEFAULT 0.0,
                total_resource_used INTEGER NOT NULL DEFAULT 0,
                waste_events INTEGER NOT NULL DEFAULT 0,
                xp_per_hour REAL NOT NULL DEFAULT 0.0,
                recent_xp_per_hour REAL NOT NULL DEFAULT 0.0,
                trend REAL NOT NULL DEFAULT 0.0,
                updated_at TEXT NOT NULL,
                PRIMARY KEY(char_key, area)
            )
            """
        )
        self.conn.execute(
            """
            CREATE TABLE IF NOT EXISTS zone_metrics_by_character_class (
                char_key TEXT NOT NULL,
                class_key TEXT NOT NULL,
                area TEXT NOT NULL,
                kills INTEGER NOT NULL DEFAULT 0,
                deaths INTEGER NOT NULL DEFAULT 0,
                total_xp INTEGER NOT NULL DEFAULT 0,
                total_time_sec REAL NOT NULL DEFAULT 0.0,
                total_resource_used INTEGER NOT NULL DEFAULT 0,
                waste_events INTEGER NOT NULL DEFAULT 0,
                xp_per_hour REAL NOT NULL DEFAULT 0.0,
                recent_xp_per_hour REAL NOT NULL DEFAULT 0.0,
                trend REAL NOT NULL DEFAULT 0.0,
                updated_at TEXT NOT NULL,
                PRIMARY KEY(char_key, class_key, area)
            )
            """
        )
        self.conn.execute(
            """
            CREATE TABLE IF NOT EXISTS level_xp_curve_by_character_class (
                char_key TEXT NOT NULL,
                class_key TEXT NOT NULL,
                level INTEGER NOT NULL,
                xp_needed INTEGER NOT NULL,
                xp_cur_seen INTEGER,
                xp_gained_total INTEGER NOT NULL DEFAULT 0,
                observed_xp_per_hour REAL NOT NULL DEFAULT 0.0,
                est_time_to_level_sec REAL,
                best_zone TEXT,
                is_bottleneck INTEGER NOT NULL DEFAULT 0,
                notes TEXT,
                updated_at TEXT NOT NULL,
                PRIMARY KEY(char_key, class_key, level)
            )
            """
        )
        self.conn.execute(
            """
            CREATE TABLE IF NOT EXISTS level_xp_curve_by_character (
                char_key TEXT NOT NULL,
                level INTEGER NOT NULL,
                xp_needed INTEGER NOT NULL,
                xp_cur_seen INTEGER,
                xp_gained_total INTEGER NOT NULL DEFAULT 0,
                observed_xp_per_hour REAL NOT NULL DEFAULT 0.0,
                est_time_to_level_sec REAL,
                best_zone TEXT,
                is_bottleneck INTEGER NOT NULL DEFAULT 0,
                notes TEXT,
                updated_at TEXT NOT NULL,
                PRIMARY KEY(char_key, level)
            )
            """
        )
        for table, index in (
            ("combat_logs", "idx_combat_logs_character"),
            ("quest_completion_logs", "idx_quest_logs_character"),
            ("learning_snapshots", "idx_learning_snapshots_character"),
        ):
            self.conn.execute(f"CREATE INDEX IF NOT EXISTS {index} ON {table}(char_key, id)")

    def _migrate_character_combat_history(self) -> None:
        """Tag encounter/boss history with the character and class that produced it."""
        for table in ("mob_encounters", "boss_fights", "combat_logs"):
            existing = {
                row["name"] for row in self.conn.execute(f"PRAGMA table_info({table})").fetchall()
            }
            for column in ("char_key", "class_key"):
                if column not in existing:
                    self.conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} TEXT")
        self.conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_mob_encounters_character_class ON mob_encounters(char_key, class_key, norm_mob_name, utc_epoch)"
        )
        self.conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_boss_fights_character_class ON boss_fights(char_key, class_key, mob_name, id)"
        )
        self.conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_combat_logs_character_class ON combat_logs(char_key, class_key, mob_name, id)"
        )

    def _migrate_mob_spawns_columns(self) -> None:
        existing = {
            row["name"]
            for row in self.conn.execute("PRAGMA table_info(mob_spawns)").fetchall()
        }
        migrations = (
            ("norm_mob_name", "TEXT"),
            ("state", "TEXT NOT NULL DEFAULT 'observed_in_room'"),
            ("source", "TEXT"),
            ("confidence", "REAL NOT NULL DEFAULT 0.5"),
            ("absent_count", "INTEGER NOT NULL DEFAULT 0"),
            ("kill_count", "INTEGER NOT NULL DEFAULT 0"),
            ("first_seen", "TEXT"),
            ("last_confirmed_sighting_ts", "REAL"),
            ("last_confirmed_kill_ts", "REAL"),
            ("last_absent_at_ts", "REAL"),
            ("first_subsequent_respawn_ts", "REAL"),
            ("observed_respawn_interval_sec", "REAL"),
            ("respawn_sample_count", "INTEGER NOT NULL DEFAULT 0"),
            ("respawn_confidence", "REAL NOT NULL DEFAULT 0.0"),
        )
        for col, col_def in migrations:
            if col not in existing:
                self.conn.execute(f"ALTER TABLE mob_spawns ADD COLUMN {col} {col_def}")
        self.conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_mob_spawns_norm ON mob_spawns(norm_mob_name, state)"
        )
        rows = self.conn.execute(
            "SELECT mob_name, room_key, last_seen FROM mob_spawns WHERE norm_mob_name IS NULL OR norm_mob_name = '' OR first_seen IS NULL"
        ).fetchall()
        for r in rows:
            norm_m, _, _ = normalize_mob_identity(str(r["mob_name"] or ""))
            self.conn.execute(
                """
                UPDATE mob_spawns
                SET norm_mob_name = COALESCE(NULLIF(norm_mob_name, ''), ?),
                    first_seen = COALESCE(first_seen, ?)
                WHERE mob_name = ? AND room_key = ?
                """,
                (norm_m or str(r["mob_name"] or "").strip().lower(), r["last_seen"], r["mob_name"], r["room_key"]),
            )

    def _migrate_quests_columns(self) -> None:
        existing = {
            row["name"]
            for row in self.conn.execute("PRAGMA table_info(quests)").fetchall()
        }
        migrations = (
            ("status", "TEXT NOT NULL DEFAULT 'pending'"),
            ("objective_type", "TEXT"),
            ("target_mob", "TEXT"),
            ("target_item", "TEXT"),
            ("target_area", "TEXT"),
            ("requirements_json", "TEXT NOT NULL DEFAULT '{}'"),
            ("steps_json", "TEXT NOT NULL DEFAULT '[]'"),
            ("current_step_index", "INTEGER NOT NULL DEFAULT 0"),
            ("rewards_text", "TEXT"),
            ("min_level", "INTEGER"),
            ("alignment_note", "TEXT"),
            ("fail_count", "INTEGER NOT NULL DEFAULT 0"),
            ("last_error", "TEXT"),
            ("updated_at", "TEXT"),
            ("raw_assignment_text", "TEXT"),
            ("quest_type", "TEXT"),
            ("source_type", "TEXT DEFAULT 'log'"),
            ("giver_room_key", "TEXT"),
            ("needs_review", "INTEGER NOT NULL DEFAULT 0"),
            ("review_reason", "TEXT"),
            ("xp_gained", "INTEGER NOT NULL DEFAULT 0"),
            ("qp_gained", "INTEGER NOT NULL DEFAULT 0"),
            ("gold_gained", "INTEGER NOT NULL DEFAULT 0"),
            ("completed_at", "TEXT"),
            ("duration_sec", "REAL"),
            ("time_remaining", "INTEGER"),
            ("room_hint", "TEXT"),
        )
        for col, col_def in migrations:
            if col not in existing:
                self.conn.execute(f"ALTER TABLE quests ADD COLUMN {col} {col_def}")

    def _migrate_character_state_columns(self) -> None:
        existing = {
            row["name"]
            for row in self.conn.execute("PRAGMA table_info(character_state)").fetchall()
        }
        migrations = (
            ("practice_points", "INTEGER"),
            ("carrying_max", "INTEGER NOT NULL DEFAULT 20"),
            ("weight_cur", "INTEGER NOT NULL DEFAULT 0"),
            ("weight_max", "INTEGER"),
            ("intelligence", "INTEGER"),
            ("charisma", "INTEGER"),
            ("gold", "INTEGER NOT NULL DEFAULT 0"),
            ("total_copper", "INTEGER NOT NULL DEFAULT 0"),
            ("order_member", "INTEGER NOT NULL DEFAULT 0"),
            ("order_name", "TEXT"),
            ("loop_character", "INTEGER NOT NULL DEFAULT 0"),
            ("prompt_has_vnum", "INTEGER NOT NULL DEFAULT 0"),
            ("combat_style", "TEXT"),
            ("stealth_flags", "TEXT"),
            ("alignment_label", "TEXT"),
            ("strength", "INTEGER"),
            ("dexterity", "INTEGER"),
            ("constitution", "INTEGER"),
            ("wisdom", "INTEGER"),
            ("luck", "INTEGER"),
            ("armor", "INTEGER"),
            ("glory", "INTEGER NOT NULL DEFAULT 0"),
            ("position", "TEXT"),
            ("train_points", "INTEGER NOT NULL DEFAULT 0"),
            ("hitroll", "INTEGER"),
            ("damroll", "INTEGER"),
            ("deity", "TEXT"),
            ("favor", "INTEGER"),
            ("mental_state", "INTEGER"),
        )
        for col, col_def in migrations:
            if col not in existing:
                self.conn.execute(
                    f"ALTER TABLE character_state ADD COLUMN {col} {col_def}"
                )

    def _ensure_singleton_state(self) -> None:
        self.conn.execute(
            """
            INSERT OR IGNORE INTO character_state (id, in_combat, prompt_verified, updated_at)
            VALUES (1, 0, 0, ?)
            """,
            (utc_now_iso(),),
        )

    def _seed_food_items(self) -> None:
        now = utc_now_iso()
        for name, kw, src in SEED_FOOD_ITEMS:
            self.conn.execute(
                """
                INSERT OR IGNORE INTO food_items (name, eat_keyword, source, added_at)
                VALUES (?, ?, ?, ?)
                """,
                (name.lower(), kw.lower(), src, now),
            )

    def close(self) -> None:
        self.conn.close()

    def log_raw_line(
        self, raw_ansi: str, plain_text: str, is_prompt: bool, parsed_kind: Optional[str]
    ) -> int:
        cur = self.conn.execute(
            """
            INSERT INTO raw_logs (ts, raw_ansi, plain_text, is_prompt, parsed_kind)
            VALUES (?, ?, ?, ?, ?)
            """,
            (utc_now_iso(), raw_ansi, plain_text, 1 if is_prompt else 0, parsed_kind),
        )
        self.conn.commit()
        return int(cur.lastrowid)

    def log_unknown_line(
        self,
        raw_ansi: str,
        plain_text: str,
        context_mode: str,
        room_vnum: Optional[int] = None,
        in_combat: bool = False,
        max_patterns: int = UNKNOWN_LINES_MAX_PATTERNS,
    ) -> int:
        now = utc_now_iso()
        norm = normalize_unknown_line(plain_text)
        existing = self.conn.execute(
            "SELECT id FROM unknown_lines WHERE norm_text = ? LIMIT 1",
            (norm,),
        ).fetchone()
        if existing:
            self.conn.execute(
                """
                UPDATE unknown_lines
                SET seen_count = seen_count + 1,
                    first_seen = COALESCE(first_seen, ts),
                    last_seen = ?,
                    room_vnum = COALESCE(?, room_vnum),
                    in_combat = MAX(in_combat, ?)
                WHERE id = ?
                """,
                (now, room_vnum, 1 if in_combat else 0, existing["id"]),
            )
            self.conn.commit()
            return int(existing["id"])

        row_cnt = self.conn.execute("SELECT COUNT(*) AS c FROM unknown_lines").fetchone()
        cnt = int(row_cnt["c"]) if row_cnt else 0
        cap = max(1, int(max_patterns))
        if cnt >= cap:
            excess = (cnt - cap) + 1
            self.conn.execute(
                """
                DELETE FROM unknown_lines
                WHERE id IN (
                    SELECT id FROM unknown_lines
                    ORDER BY resolved DESC, COALESCE(last_seen, ts) ASC, id ASC
                    LIMIT ?
                )
                """,
                (excess,),
            )

        cur = self.conn.execute(
            """
            INSERT INTO unknown_lines (
                ts, raw_ansi, plain_text, norm_text, seen_count, first_seen, last_seen,
                context_mode, room_vnum, in_combat
            ) VALUES (?, ?, ?, ?, 1, ?, ?, ?, ?, ?)
            """,
            (
                now,
                raw_ansi,
                plain_text,
                norm,
                now,
                now,
                context_mode,
                room_vnum,
                1 if in_combat else 0,
            ),
        )
        self.conn.commit()
        return int(cur.lastrowid)

    def get_unknown_lines_distinct_count(self, unresolved_only: bool = True) -> int:
        where = "WHERE resolved = 0" if unresolved_only else ""
        row = self.conn.execute(
            f"SELECT COUNT(DISTINCT COALESCE(norm_text, LOWER(TRIM(plain_text)))) AS c FROM unknown_lines {where}"
        ).fetchone()
        return int(row["c"]) if row else 0

    def log_command_outcome(
        self,
        command: str,
        fingerprint: tuple[Any, ...],
        outcome: str,
        response_excerpt: Optional[str] = None,
        cooldown_seconds: float = 0.0,
        error_detail: Optional[str] = None,
    ) -> int:
        cur = self.conn.execute(
            """
            INSERT INTO command_log (
                ts, command, fingerprint_json, outcome, response_excerpt, cooldown_seconds, error_detail
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                utc_now_iso(),
                command,
                json.dumps(list(fingerprint)),
                outcome,
                response_excerpt,
                cooldown_seconds,
                error_detail,
            ),
        )
        self.conn.commit()
        return int(cur.lastrowid)

    def get_food_items(self) -> list[dict[str, Any]]:
        rows = self.conn.execute("SELECT * FROM food_items ORDER BY name ASC").fetchall()
        return [dict(r) for r in rows]

    def upsert_food_item(self, name: str, eat_keyword: str, source: str) -> None:
        self.conn.execute(
            """
            INSERT INTO food_items (name, eat_keyword, source, added_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(name) DO UPDATE SET
                eat_keyword = excluded.eat_keyword,
                source = excluded.source
            """,
            (name.strip().lower(), eat_keyword.strip().lower(), source, utc_now_iso()),
        )
        self.conn.commit()

    def update_character_vitals(self, **fields: Any) -> None:
        if not fields:
            return
        leveled_up = False
        if "level" in fields and fields["level"] is not None:
            cur_row = self.conn.execute(
                "SELECT level FROM character_state WHERE id = 1"
            ).fetchone()
            cur_lvl = cur_row["level"] if cur_row else None
            if cur_lvl is not None and int(fields["level"]) > int(cur_lvl):
                leveled_up = True
        fields["updated_at"] = utc_now_iso()
        cols = ", ".join(f"{k} = ?" for k in fields)
        vals = list(fields.values())
        self.conn.execute(f"UPDATE character_state SET {cols} WHERE id = 1", vals)
        self.conn.commit()
        if leveled_up:
            self.set_kv("loadout_reeval_needed", True)

    def get_character_state(self) -> dict[str, Any]:
        row = self.conn.execute("SELECT * FROM character_state WHERE id = 1").fetchone()
        return dict(row) if row else {}

    _SCOPED_KV_EXACT: tuple[str, ...] = (
        "bootstrap_done",
        "bootstrap_started",
        "starter_bootstrap_done",
        "hilorex_say_no_done",
        "hilorex_new_char_prompt_seen",
        "hilorex_bow_done",
        "starter_chest_empty_verified",
        "starter_mana_regen_hint",
        "recall_choice",
        "recall_room_key",
        "active_hunt_target",
        "active_hunt_keyword",
        "best_known_loadout",
        "pending_bag_upgrades",
        "loadout_reeval_needed",
        "carried_bag_contents",
        "carry_relief_needed",
        "vault_contents",
        "repair_needed",
        "last_durability_warning",
        "equipped_weapon_type",
        "unidentified_items_flagged",
        "last_outleveled_recheck_level",
        "last_level_up_ts",
        "last_killed_mob",
        "last_fled_mob",
        "killtrack_fifo_ring",
        "flee_avoid_mobs",
        "zero_xp_mobs",
        "mob_align_deltas",
        "mob_consider_ts",
        "variety_cycle_recommended_for",
        "recommended_hunting_area",
        "best_xp_per_min_target",
        "target_xp_per_min_ranking",
        "zone_xp_per_min_ranking",
        "top_time_sinks_actions",
        "mastery_metrics",
        "corpse_recovery",
        "sleep_blocked_by_fever",
        "sleep_blocked_by_fever_until",
        "sleep_fever_until_utc",
        "sleep_hazard_pending_wake",
        "light_needed",
        "light_out_pending",
        "hallucinating_until_utc",
        "race_trouble_active",
        "race_trouble_until",
        "stun_hold_until_utc",
        "last_room_entry",
        "data_gate_skips",
        "bottleneck_levels",
        "boss_readiness_blocked",
        "boss_danger_rooms",
        "active_buffs",
        "active_debuffs",
        "active_affect_timestamps",
        "scarlet_embrace_blocked",
        "practice_query_requires_trainer",
        "active_bot_prompt_format",
        "active_bot_fprompt_format",
        "bot_prompt_r_verified",
        "remort_state",
    )

    def _collect_character_scoped_kv(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        placeholders = ",".join("?" for _ in self._SCOPED_KV_EXACT)
        rows = self.conn.execute(
            f"""
            SELECT key, value_json FROM bot_kv
            WHERE key IN ({placeholders})
               OR key LIKE 'combat_rotation:%'
               OR key LIKE 'practice_sync_meta:%'
            """,
            self._SCOPED_KV_EXACT,
        ).fetchall()
        for r in rows:
            try:
                out[str(r["key"])] = json.loads(r["value_json"])
            except Exception:
                pass
        return out

    # ── Structured Scientific Discovery Persistence (Claims, Hypotheses, Protocols, Trials, Facts, Contradictions) ──

    def _migrate_discovery_tables(self) -> None:
        """Idempotently add any missing columns on upgraded discovery tables while preserving rows."""
        expected: dict[str, tuple[tuple[str, str], ...]] = {
            "help_claims": (
                ("source_table", "TEXT NOT NULL DEFAULT 'help_topics'"),
                ("source_command", "TEXT NOT NULL DEFAULT ''"),
                ("source_sha256", "TEXT"),
                ("provenance", "TEXT NOT NULL DEFAULT 'documented_help'"),
                ("verification_status", "TEXT NOT NULL DEFAULT 'untested'"),
                ("confidence", "REAL NOT NULL DEFAULT 0.5"),
            ),
            "mechanic_hypotheses": (
                ("prediction", "TEXT NOT NULL DEFAULT ''"),
                ("variables_json", "TEXT NOT NULL DEFAULT '{}'"),
                ("controls_json", "TEXT NOT NULL DEFAULT '{}'"),
                ("expected_observation", "TEXT NOT NULL DEFAULT ''"),
                ("safety_requirements_json", "TEXT NOT NULL DEFAULT '{}'"),
                ("source_claim_id", "TEXT"),
                ("undocumented", "INTEGER NOT NULL DEFAULT 0"),
                ("clean_trial_count", "INTEGER NOT NULL DEFAULT 0"),
                ("confounded_trial_count", "INTEGER NOT NULL DEFAULT 0"),
                ("control_count", "INTEGER NOT NULL DEFAULT 0"),
                ("treatment_count", "INTEGER NOT NULL DEFAULT 0"),
                ("mean_effect", "REAL"),
                ("variance_effect", "REAL"),
                ("stddev_effect", "REAL"),
                ("uncertainty_bound", "REAL"),
                ("context_summary_json", "TEXT NOT NULL DEFAULT '{}'"),
            ),
            "experiment_protocols": (
                ("confound_checks_json", "TEXT NOT NULL DEFAULT '[]'"),
                ("safety_bounds_json", "TEXT NOT NULL DEFAULT '{}'"),
                ("min_clean_trials", "INTEGER NOT NULL DEFAULT 3"),
                ("min_control_trials", "INTEGER NOT NULL DEFAULT 2"),
            ),
            "experiment_trials": (
                ("confounded", "INTEGER NOT NULL DEFAULT 0"),
                ("confound_reasons_json", "TEXT NOT NULL DEFAULT '[]'"),
                ("context_key", "TEXT NOT NULL DEFAULT ''"),
                ("observed_metric", "REAL"),
                ("observed_label", "TEXT NOT NULL DEFAULT ''"),
            ),
            "discovery_facts": (
                ("context_key", "TEXT NOT NULL DEFAULT ''"),
                ("clean_sample_count", "INTEGER NOT NULL DEFAULT 0"),
                ("mean_val", "REAL"),
                ("variance_val", "REAL"),
                ("stddev_val", "REAL"),
                ("uncertainty_low", "REAL"),
                ("uncertainty_high", "REAL"),
                ("context_conditions_json", "TEXT NOT NULL DEFAULT '{}'"),
                ("supporting_hypothesis_id", "TEXT"),
                ("source_claim_id", "TEXT"),
            ),
            "contradictions": (
                ("claim_id", "TEXT"),
                ("hypothesis_id", "TEXT"),
                ("severity", "REAL NOT NULL DEFAULT 0.5"),
                ("notes", "TEXT NOT NULL DEFAULT ''"),
            ),
        }
        for table, cols in expected.items():
            existing_cols = {
                row["name"]
                for row in self.conn.execute(f"PRAGMA table_info({table})").fetchall()
            }
            for col_name, col_def in cols:
                if col_name not in existing_cols:
                    self.conn.execute(f"ALTER TABLE {table} ADD COLUMN {col_name} {col_def}")
        self.conn.commit()

    def upsert_help_claim(
        self,
        claim_id: str,
        *,
        topic: str,
        entity_type: str,
        entity_name: str,
        category: str,
        predicate: str,
        claim_text: str,
        source_snippet: str,
        structured: Optional[dict[str, Any]] = None,
        source_table: str = "help_topics",
        source_command: str = "",
        source_sha256: Optional[str] = None,
        provenance: str = "documented_help",
        verification_status: str = "untested",
        confidence: float = 0.5,
    ) -> dict[str, Any]:
        if verification_status not in VALID_DISCOVERY_STATUSES:
            raise ValueError(f"Invalid discovery status: {verification_status!r}")
        if provenance not in VALID_CLAIM_PROVENANCES:
            raise ValueError(f"Invalid claim provenance: {provenance!r}")
        now = utc_now_iso()
        self.conn.execute(
            """
            INSERT INTO help_claims (
                claim_id, topic, entity_type, entity_name, category, predicate,
                claim_text, structured_json, source_snippet, source_table, source_command,
                source_sha256, provenance, verification_status, confidence, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(claim_id) DO UPDATE SET
                claim_text = excluded.claim_text,
                structured_json = excluded.structured_json,
                source_snippet = excluded.source_snippet,
                source_sha256 = COALESCE(excluded.source_sha256, help_claims.source_sha256),
                provenance = excluded.provenance,
                verification_status = CASE
                    WHEN help_claims.verification_status IN ('validated', 'refuted', 'context-dependent')
                         AND excluded.verification_status = 'untested'
                    THEN help_claims.verification_status
                    ELSE excluded.verification_status END,
                confidence = CASE
                    WHEN help_claims.verification_status IN ('validated', 'refuted', 'context-dependent')
                         AND excluded.verification_status = 'untested'
                    THEN help_claims.confidence
                    ELSE excluded.confidence END,
                updated_at = excluded.updated_at
            """,
            (
                str(claim_id),
                str(topic).strip(),
                str(entity_type).strip().lower(),
                str(entity_name).strip(),
                str(category).strip().lower(),
                str(predicate).strip().lower(),
                str(claim_text).strip(),
                json.dumps(structured or {}, sort_keys=True),
                str(source_snippet),
                str(source_table),
                str(source_command),
                source_sha256,
                provenance,
                verification_status,
                float(confidence),
                now,
                now,
            ),
        )
        self.conn.commit()
        row = self.conn.execute(
            "SELECT * FROM help_claims WHERE claim_id = ?", (str(claim_id),)
        ).fetchone()
        if not row:
            return {}
        d = dict(row)
        d["structured"] = self._decode_json_field(d.get("structured_json"), {})
        return d

    def query_help_claims(
        self,
        *,
        topic: Optional[str] = None,
        entity_type: Optional[str] = None,
        entity_name: Optional[str] = None,
        predicate: Optional[str] = None,
        provenance: Optional[str] = None,
        verification_status: Optional[str] = None,
        limit: int = 500,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if topic is not None:
            clauses.append("UPPER(topic) = UPPER(?)")
            params.append(topic.strip())
        if entity_type is not None:
            clauses.append("LOWER(entity_type) = LOWER(?)")
            params.append(entity_type.strip())
        if entity_name is not None:
            clauses.append("LOWER(entity_name) = LOWER(?)")
            params.append(entity_name.strip())
        if predicate is not None:
            clauses.append("LOWER(predicate) = LOWER(?)")
            params.append(predicate.strip())
        if provenance is not None:
            clauses.append("provenance = ?")
            params.append(provenance)
        if verification_status is not None:
            clauses.append("verification_status = ?")
            params.append(verification_status)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(max(1, int(limit)))
        rows = self.conn.execute(
            f"SELECT * FROM help_claims {where} ORDER BY updated_at DESC, claim_id ASC LIMIT ?",
            tuple(params),
        ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            d["structured"] = self._decode_json_field(d.get("structured_json"), {})
            out.append(d)
        return out

    def upsert_mechanic_hypothesis(
        self,
        hypothesis_id: str,
        *,
        entity_type: str,
        entity_name: str,
        field_name: str,
        statement: str,
        prediction: str = "",
        char_key: Optional[str] = None,
        variables: Optional[dict[str, Any]] = None,
        controls: Optional[dict[str, Any]] = None,
        expected_observation: str = "",
        safety_requirements: Optional[dict[str, Any]] = None,
        source_claim_id: Optional[str] = None,
        undocumented: bool = False,
        status: str = "untested",
        confidence: float = 0.0,
        trial_count: int = 0,
        clean_trial_count: int = 0,
        confounded_trial_count: int = 0,
        control_count: int = 0,
        treatment_count: int = 0,
        mean_effect: Optional[float] = None,
        variance_effect: Optional[float] = None,
        stddev_effect: Optional[float] = None,
        uncertainty_bound: Optional[float] = None,
        context_summary: Optional[dict[str, Any]] = None,
        resolution_note: str = "",
    ) -> dict[str, Any]:
        if status not in VALID_DISCOVERY_STATUSES:
            raise ValueError(f"Invalid discovery hypothesis status: {status!r}")
        now = utc_now_iso()
        existing = self.get_mechanic_hypothesis(hypothesis_id)
        created_at = (existing or {}).get("created_at") or now
        self.conn.execute(
            """
            INSERT INTO mechanic_hypotheses (
                hypothesis_id, char_key, entity_type, entity_name, field_name,
                statement, prediction, variables_json, controls_json,
                expected_observation, safety_requirements_json, source_claim_id,
                undocumented, status, confidence, trial_count, clean_trial_count,
                confounded_trial_count, control_count, treatment_count,
                mean_effect, variance_effect, stddev_effect, uncertainty_bound,
                context_summary_json, resolution_note, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(hypothesis_id) DO UPDATE SET
                statement = excluded.statement,
                prediction = excluded.prediction,
                variables_json = excluded.variables_json,
                controls_json = excluded.controls_json,
                expected_observation = excluded.expected_observation,
                safety_requirements_json = excluded.safety_requirements_json,
                source_claim_id = COALESCE(excluded.source_claim_id, mechanic_hypotheses.source_claim_id),
                undocumented = MAX(mechanic_hypotheses.undocumented, excluded.undocumented),
                status = excluded.status,
                confidence = excluded.confidence,
                trial_count = excluded.trial_count,
                clean_trial_count = excluded.clean_trial_count,
                confounded_trial_count = excluded.confounded_trial_count,
                control_count = excluded.control_count,
                treatment_count = excluded.treatment_count,
                mean_effect = excluded.mean_effect,
                variance_effect = excluded.variance_effect,
                stddev_effect = excluded.stddev_effect,
                uncertainty_bound = excluded.uncertainty_bound,
                context_summary_json = excluded.context_summary_json,
                resolution_note = excluded.resolution_note,
                updated_at = excluded.updated_at
            """,
            (
                str(hypothesis_id),
                str(char_key).strip().lower() if char_key else None,
                str(entity_type).strip().lower(),
                str(entity_name).strip(),
                str(field_name).strip().lower(),
                str(statement),
                str(prediction),
                json.dumps(variables or {}, sort_keys=True),
                json.dumps(controls or {}, sort_keys=True),
                str(expected_observation),
                json.dumps(safety_requirements or {}, sort_keys=True),
                source_claim_id,
                1 if undocumented else 0,
                status,
                float(confidence),
                int(trial_count),
                int(clean_trial_count),
                int(confounded_trial_count),
                int(control_count),
                int(treatment_count),
                float(mean_effect) if mean_effect is not None else None,
                float(variance_effect) if variance_effect is not None else None,
                float(stddev_effect) if stddev_effect is not None else None,
                float(uncertainty_bound) if uncertainty_bound is not None else None,
                json.dumps(context_summary or {}, sort_keys=True),
                str(resolution_note),
                created_at,
                now,
            ),
        )
        self.conn.commit()
        return self.get_mechanic_hypothesis(hypothesis_id) or {}

    def _hydrate_mechanic_hypothesis(self, row: Any) -> dict[str, Any]:
        d = dict(row)
        d["undocumented"] = bool(d.get("undocumented"))
        d["variables"] = self._decode_json_field(d.get("variables_json"), {})
        d["controls"] = self._decode_json_field(d.get("controls_json"), {})
        d["safety_requirements"] = self._decode_json_field(d.get("safety_requirements_json"), {})
        d["context_summary"] = self._decode_json_field(d.get("context_summary_json"), {})
        return d

    def get_mechanic_hypothesis(self, hypothesis_id: str) -> Optional[dict[str, Any]]:
        row = self.conn.execute(
            "SELECT * FROM mechanic_hypotheses WHERE hypothesis_id = ?",
            (str(hypothesis_id),),
        ).fetchone()
        return self._hydrate_mechanic_hypothesis(row) if row else None

    def list_mechanic_hypotheses(
        self,
        *,
        status: Optional[str] = None,
        entity_type: Optional[str] = None,
        entity_name: Optional[str] = None,
        undocumented_only: bool = False,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if status is not None:
            clauses.append("status = ?")
            params.append(status)
        if entity_type is not None:
            clauses.append("LOWER(entity_type) = LOWER(?)")
            params.append(entity_type.strip())
        if entity_name is not None:
            clauses.append("LOWER(entity_name) = LOWER(?)")
            params.append(entity_name.strip())
        if undocumented_only:
            clauses.append("undocumented = 1")
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(max(1, int(limit)))
        rows = self.conn.execute(
            f"SELECT * FROM mechanic_hypotheses {where} ORDER BY updated_at DESC LIMIT ?",
            tuple(params),
        ).fetchall()
        return [self._hydrate_mechanic_hypothesis(r) for r in rows]

    def upsert_experiment_protocol(
        self,
        protocol_id: str,
        *,
        hypothesis_id: Optional[str],
        name: str,
        entity_type: str,
        entity_name: str,
        field_name: str,
        control_commands: Optional[list[str]] = None,
        treatment_commands: Optional[list[str]] = None,
        variables: Optional[dict[str, Any]] = None,
        confound_checks: Optional[list[str]] = None,
        safety_bounds: Optional[dict[str, Any]] = None,
        min_clean_trials: int = 3,
        min_control_trials: int = 2,
    ) -> dict[str, Any]:
        now = utc_now_iso()
        self.conn.execute(
            """
            INSERT INTO experiment_protocols (
                protocol_id, hypothesis_id, name, entity_type, entity_name, field_name,
                control_commands_json, treatment_commands_json, variables_json,
                confound_checks_json, safety_bounds_json, min_clean_trials,
                min_control_trials, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(protocol_id) DO UPDATE SET
                hypothesis_id = COALESCE(excluded.hypothesis_id, experiment_protocols.hypothesis_id),
                name = excluded.name,
                control_commands_json = excluded.control_commands_json,
                treatment_commands_json = excluded.treatment_commands_json,
                variables_json = excluded.variables_json,
                confound_checks_json = excluded.confound_checks_json,
                safety_bounds_json = excluded.safety_bounds_json,
                min_clean_trials = excluded.min_clean_trials,
                min_control_trials = excluded.min_control_trials,
                updated_at = excluded.updated_at
            """,
            (
                str(protocol_id),
                hypothesis_id,
                str(name),
                str(entity_type).strip().lower(),
                str(entity_name).strip(),
                str(field_name).strip().lower(),
                json.dumps(list(control_commands or [])),
                json.dumps(list(treatment_commands or [])),
                json.dumps(variables or {}, sort_keys=True),
                json.dumps(list(confound_checks or [])),
                json.dumps(safety_bounds or {}, sort_keys=True),
                max(2, int(min_clean_trials)),
                max(0, int(min_control_trials)),
                now,
                now,
            ),
        )
        self.conn.commit()
        return self.get_experiment_protocol(protocol_id) or {}

    def get_experiment_protocol(self, protocol_id: str) -> Optional[dict[str, Any]]:
        row = self.conn.execute(
            "SELECT * FROM experiment_protocols WHERE protocol_id = ?",
            (str(protocol_id),),
        ).fetchone()
        if not row:
            return None
        d = dict(row)
        d["control_commands"] = self._decode_json_field(d.get("control_commands_json"), [])
        d["treatment_commands"] = self._decode_json_field(d.get("treatment_commands_json"), [])
        d["variables"] = self._decode_json_field(d.get("variables_json"), {})
        d["confound_checks"] = self._decode_json_field(d.get("confound_checks_json"), [])
        d["safety_bounds"] = self._decode_json_field(d.get("safety_bounds_json"), {})
        return d

    def record_experiment_trial(
        self,
        trial_id: str,
        *,
        protocol_id: Optional[str],
        hypothesis_id: Optional[str],
        char_key: str,
        trial_arm: str = "treatment",
        command: str,
        pre_state: Optional[dict[str, Any]] = None,
        raw_response: str = "",
        plain_response: str = "",
        post_state: Optional[dict[str, Any]] = None,
        delta: Optional[dict[str, Any]] = None,
        observed_metric: Optional[float] = None,
        observed_label: str = "",
        started_utc: Optional[float] = None,
        completed_utc: Optional[float] = None,
        elapsed_sec: Optional[float] = None,
        confounded: bool = False,
        confound_reasons: Optional[list[str]] = None,
        context_key: str = "",
        provenance: str = "live_observation",
    ) -> dict[str, Any]:
        arm = str(trial_arm or "treatment").strip().lower()
        if arm not in ("control", "treatment"):
            raise ValueError(f"Invalid trial_arm: {trial_arm!r}")
        if provenance not in VALID_RESEARCH_EVIDENCE_PROVENANCES:
            raise ValueError(f"Invalid experiment trial provenance: {provenance!r}")
        now_u = self._now_utc()
        st_u = valid_utc_epoch(started_utc) or now_u
        end_u = valid_utc_epoch(completed_utc) or now_u
        dur = float(elapsed_sec) if elapsed_sec is not None else max(0.0, end_u - st_u)
        now_iso = utc_now_iso()
        self.conn.execute(
            """
            INSERT INTO experiment_trials (
                trial_id, protocol_id, hypothesis_id, char_key, trial_arm, command,
                pre_state_json, raw_response, plain_response, post_state_json, delta_json,
                observed_metric, observed_label, started_utc, completed_utc, elapsed_sec,
                confounded, confound_reasons_json, context_key, provenance, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                str(trial_id),
                protocol_id,
                hypothesis_id,
                str(char_key).strip().lower() or "unknown",
                arm,
                str(command),
                json.dumps(pre_state or {}, sort_keys=True),
                str(raw_response),
                str(plain_response),
                json.dumps(post_state or {}, sort_keys=True),
                json.dumps(delta or {}, sort_keys=True),
                float(observed_metric) if observed_metric is not None else None,
                str(observed_label),
                float(st_u),
                float(end_u),
                float(dur),
                1 if confounded else 0,
                json.dumps(list(confound_reasons or [])),
                str(context_key or ""),
                provenance,
                now_iso,
            ),
        )
        self.conn.commit()
        rows = self.list_experiment_trials(hypothesis_id=hypothesis_id, limit=1)
        for r in rows:
            if r["trial_id"] == str(trial_id):
                return r
        return {"trial_id": str(trial_id), "hypothesis_id": hypothesis_id, "confounded": bool(confounded)}

    def list_experiment_trials(
        self,
        *,
        hypothesis_id: Optional[str] = None,
        protocol_id: Optional[str] = None,
        trial_arm: Optional[str] = None,
        exclude_confounded: bool = False,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if hypothesis_id is not None:
            clauses.append("hypothesis_id = ?")
            params.append(hypothesis_id)
        if protocol_id is not None:
            clauses.append("protocol_id = ?")
            params.append(protocol_id)
        if trial_arm is not None:
            clauses.append("trial_arm = ?")
            params.append(trial_arm)
        if exclude_confounded:
            clauses.append("confounded = 0")
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(max(1, int(limit)))
        rows = self.conn.execute(
            f"SELECT * FROM experiment_trials {where} ORDER BY completed_utc DESC, created_at DESC LIMIT ?",
            tuple(params),
        ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            d["pre_state"] = self._decode_json_field(d.get("pre_state_json"), {})
            d["post_state"] = self._decode_json_field(d.get("post_state_json"), {})
            d["delta"] = self._decode_json_field(d.get("delta_json"), {})
            d["confound_reasons"] = self._decode_json_field(d.get("confound_reasons_json"), [])
            d["confounded"] = bool(d.get("confounded"))
            out.append(d)
        return out

    def upsert_discovery_fact(
        self,
        fact_id: str,
        *,
        entity_type: str,
        entity_name: str,
        field_name: str,
        fact_value: Any,
        summary: str,
        context_key: str = "",
        status: str = "untested",
        provenance: str = "documented_help",
        confidence: float = 0.0,
        sample_count: int = 0,
        clean_sample_count: int = 0,
        mean_val: Optional[float] = None,
        variance_val: Optional[float] = None,
        stddev_val: Optional[float] = None,
        uncertainty_low: Optional[float] = None,
        uncertainty_high: Optional[float] = None,
        context_conditions: Optional[dict[str, Any]] = None,
        supporting_hypothesis_id: Optional[str] = None,
        source_claim_id: Optional[str] = None,
    ) -> dict[str, Any]:
        if status not in VALID_DISCOVERY_STATUSES:
            raise ValueError(f"Invalid discovery fact status: {status!r}")
        if provenance not in VALID_CLAIM_PROVENANCES:
            raise ValueError(f"Invalid discovery fact provenance: {provenance!r}")
        now = utc_now_iso()
        self.conn.execute(
            """
            INSERT INTO discovery_facts (
                fact_id, entity_type, entity_name, field_name, context_key,
                fact_value_json, summary, status, provenance, confidence,
                sample_count, clean_sample_count, mean_val, variance_val, stddev_val,
                uncertainty_low, uncertainty_high, context_conditions_json,
                supporting_hypothesis_id, source_claim_id, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(entity_type, entity_name, field_name, context_key) DO UPDATE SET
                fact_value_json = excluded.fact_value_json,
                summary = excluded.summary,
                status = excluded.status,
                provenance = excluded.provenance,
                confidence = excluded.confidence,
                sample_count = excluded.sample_count,
                clean_sample_count = excluded.clean_sample_count,
                mean_val = excluded.mean_val,
                variance_val = excluded.variance_val,
                stddev_val = excluded.stddev_val,
                uncertainty_low = excluded.uncertainty_low,
                uncertainty_high = excluded.uncertainty_high,
                context_conditions_json = excluded.context_conditions_json,
                supporting_hypothesis_id = COALESCE(excluded.supporting_hypothesis_id, discovery_facts.supporting_hypothesis_id),
                source_claim_id = COALESCE(excluded.source_claim_id, discovery_facts.source_claim_id),
                updated_at = excluded.updated_at
            """,
            (
                str(fact_id),
                str(entity_type).strip().lower(),
                str(entity_name).strip(),
                str(field_name).strip().lower(),
                str(context_key or ""),
                json.dumps(fact_value),
                str(summary),
                status,
                provenance,
                float(confidence),
                int(sample_count),
                int(clean_sample_count),
                float(mean_val) if mean_val is not None else None,
                float(variance_val) if variance_val is not None else None,
                float(stddev_val) if stddev_val is not None else None,
                float(uncertainty_low) if uncertainty_low is not None else None,
                float(uncertainty_high) if uncertainty_high is not None else None,
                json.dumps(context_conditions or {}, sort_keys=True),
                supporting_hypothesis_id,
                source_claim_id,
                now,
                now,
            ),
        )
        self.conn.commit()
        rows = self.query_discovery_facts(
            entity_type=entity_type,
            entity_name=entity_name,
            field_name=field_name,
            limit=20,
        )
        for r in rows:
            if r["context_key"] == str(context_key or ""):
                return r
        return rows[0] if rows else {}

    def query_discovery_facts(
        self,
        *,
        entity_type: Optional[str] = None,
        entity_name: Optional[str] = None,
        field_name: Optional[str] = None,
        status: Optional[str] = None,
        validated_only: bool = False,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if entity_type is not None:
            clauses.append("LOWER(entity_type) = LOWER(?)")
            params.append(entity_type.strip())
        if entity_name is not None:
            clauses.append("LOWER(entity_name) = LOWER(?)")
            params.append(entity_name.strip())
        if field_name is not None:
            clauses.append("LOWER(field_name) = LOWER(?)")
            params.append(field_name.strip())
        if status is not None:
            clauses.append("status = ?")
            params.append(status)
        if validated_only:
            clauses.append("status IN ('validated', 'context-dependent')")
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(max(1, int(limit)))
        rows = self.conn.execute(
            f"SELECT * FROM discovery_facts {where} ORDER BY confidence DESC, updated_at DESC LIMIT ?",
            tuple(params),
        ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            try:
                d["fact_value"] = json.loads(d.get("fact_value_json") or "null")
            except Exception:
                d["fact_value"] = d.get("fact_value_json")
            d["context_conditions"] = self._decode_json_field(d.get("context_conditions_json"), {})
            out.append(d)
        return out

    def record_discovery_contradiction(
        self,
        *,
        entity_type: str,
        entity_name: str,
        field_name: str,
        documented_value: str,
        documented_source: str,
        observed_value: str,
        observed_source: str,
        documented_provenance: str = "documented_help",
        observed_provenance: str = "live_observation",
        claim_id: Optional[str] = None,
        hypothesis_id: Optional[str] = None,
        status: str = "open",
        severity: float = 0.5,
        notes: str = "",
    ) -> int:
        now = utc_now_iso()
        cur = self.conn.execute(
            """
            INSERT INTO contradictions (
                entity_type, entity_name, field_name, claim_id, hypothesis_id,
                documented_value, documented_source, documented_provenance,
                observed_value, observed_source, observed_provenance,
                status, severity, notes, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                str(entity_type).strip().lower(),
                str(entity_name).strip(),
                str(field_name).strip().lower(),
                claim_id,
                hypothesis_id,
                str(documented_value),
                str(documented_source),
                str(documented_provenance),
                str(observed_value),
                str(observed_source),
                str(observed_provenance),
                str(status),
                float(severity),
                str(notes),
                now,
                now,
            ),
        )
        self.conn.commit()
        return int(cur.lastrowid or 0)

    def list_discovery_contradictions(
        self,
        *,
        entity_type: Optional[str] = None,
        entity_name: Optional[str] = None,
        status: Optional[str] = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if entity_type is not None:
            clauses.append("LOWER(entity_type) = LOWER(?)")
            params.append(entity_type.strip())
        if entity_name is not None:
            clauses.append("LOWER(entity_name) = LOWER(?)")
            params.append(entity_name.strip())
        if status is not None:
            clauses.append("status = ?")
            params.append(status)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(max(1, int(limit)))
        rows = self.conn.execute(
            f"SELECT * FROM contradictions {where} ORDER BY contradiction_id DESC LIMIT ?",
            tuple(params),
        ).fetchall()
        return [dict(r) for r in rows]

    def save_character_snapshot(self, char_name: Optional[str] = None) -> Optional[dict[str, Any]]:
        """Persist active character's singleton state, bootstrap steps, gear, consumables, quests, and scoped KV."""
        st = self.get_character_state()
        eff_name = str(char_name or st.get("char_name") or "").strip()
        if not eff_name:
            return None
        ck = self._normalize_char_key(eff_name)
        st_name = str(st.get("char_name") or "").strip().lower()
        if st_name and st_name != ck:
            # Never overwrite another character's snapshot with stale singleton state from a different char
            return self.get_character_snapshot(ck)
        bootstrap_rows = [dict(r) for r in self.conn.execute("SELECT * FROM bootstrap_steps ORDER BY step_name ASC").fetchall()]
        gear_rows = [dict(r) for r in self.conn.execute("SELECT * FROM equipped_gear ORDER BY slot ASC").fetchall()]
        cons_rows = [dict(r) for r in self.conn.execute("SELECT * FROM consumables ORDER BY item_key ASC").fetchall()]
        quest_rows = [dict(r) for r in self.conn.execute("SELECT * FROM quests ORDER BY name ASC").fetchall()]
        scoped_kv = self._collect_character_scoped_kv()
        now = utc_now_iso()
        self.conn.execute(
            """
            INSERT INTO character_state_snapshots (
                char_key, char_name, state_json, bootstrap_steps_json,
                equipped_gear_json, consumables_json, quests_json, scoped_kv_json, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(char_key) DO UPDATE SET
                char_name = excluded.char_name,
                state_json = excluded.state_json,
                bootstrap_steps_json = excluded.bootstrap_steps_json,
                equipped_gear_json = excluded.equipped_gear_json,
                consumables_json = excluded.consumables_json,
                quests_json = excluded.quests_json,
                scoped_kv_json = excluded.scoped_kv_json,
                updated_at = excluded.updated_at
            """,
            (
                ck,
                eff_name,
                json.dumps(st),
                json.dumps(bootstrap_rows),
                json.dumps(gear_rows),
                json.dumps(cons_rows),
                json.dumps(quest_rows),
                json.dumps(scoped_kv),
                now,
            ),
        )
        self.conn.commit()
        return self.get_character_snapshot(ck)

    def get_character_snapshot(self, char_name: str) -> Optional[dict[str, Any]]:
        if not char_name or not str(char_name).strip():
            return None
        ck = self._normalize_char_key(char_name)
        row = self.conn.execute(
            "SELECT * FROM character_state_snapshots WHERE char_key = ?", (ck,)
        ).fetchone()
        if not row:
            return None
        d = dict(row)
        d["state"] = self._decode_json_field(d.get("state_json"), {})
        d["bootstrap_steps"] = self._decode_json_field(d.get("bootstrap_steps_json"), [])
        d["equipped_gear"] = self._decode_json_field(d.get("equipped_gear_json"), [])
        d["consumables"] = self._decode_json_field(d.get("consumables_json"), [])
        d["quests"] = self._decode_json_field(d.get("quests_json"), [])
        d["scoped_kv"] = self._decode_json_field(d.get("scoped_kv_json"), {})
        return d

    def _clear_character_singleton_tables(self, *, next_char_name: Optional[str] = None) -> None:
        now = utc_now_iso()
        self.conn.execute("DELETE FROM bootstrap_steps")
        self.conn.execute("DELETE FROM equipped_gear")
        self.conn.execute("DELETE FROM consumables")
        self.conn.execute("DELETE FROM quests")
        # Clear character-scoped KV entries
        placeholders = ",".join("?" for _ in self._SCOPED_KV_EXACT)
        self.conn.execute(
            f"""
            DELETE FROM bot_kv
            WHERE key IN ({placeholders})
               OR key LIKE 'combat_rotation:%'
               OR key LIKE 'practice_sync_meta:%'
            """,
            self._SCOPED_KV_EXACT,
        )
        # Reset character_state row id=1 cleanly using column SQLite defaults for all migrated NOT NULL columns
        self.conn.execute("DELETE FROM character_state WHERE id = 1")
        self.conn.execute(
            "INSERT INTO character_state (id, char_name, updated_at) VALUES (1, ?, ?)",
            (next_char_name, now),
        )
        self.conn.commit()

    def restore_character_snapshot(
        self,
        char_name: str,
        *,
        reset_if_missing: bool = True,
    ) -> dict[str, Any]:
        """Restore a character's isolated state snapshot into singleton tables (or cleanly reset if new)."""
        ck = self._normalize_char_key(char_name)
        snap = self.get_character_snapshot(ck)
        if not snap:
            if reset_if_missing:
                self._clear_character_singleton_tables(next_char_name=char_name.strip())
            self.set_kv("active_snapshot_char", ck)
            return {"restored": False, "reset": bool(reset_if_missing), "char_key": ck}

        self._clear_character_singleton_tables(next_char_name=snap.get("char_name") or char_name.strip())
        now = utc_now_iso()
        st = snap.get("state") or {}
        valid_cs_cols = {
            row["name"]
            for row in self.conn.execute("PRAGMA table_info(character_state)").fetchall()
        } - {"id"}
        st_fields = {k: v for k, v in st.items() if k in valid_cs_cols}
        st_fields["char_name"] = st_fields.get("char_name") or snap.get("char_name") or char_name.strip()
        st_fields["updated_at"] = now
        if st_fields:
            cols_sql = ", ".join(f"{k} = ?" for k in st_fields)
            self.conn.execute(f"UPDATE character_state SET {cols_sql} WHERE id = 1", list(st_fields.values()))

        valid_bs = {r["name"] for r in self.conn.execute("PRAGMA table_info(bootstrap_steps)").fetchall()}
        for row in snap.get("bootstrap_steps") or []:
            ins = {k: v for k, v in row.items() if k in valid_bs}
            if ins.get("step_name"):
                cols = list(ins.keys())
                self.conn.execute(
                    f"INSERT OR REPLACE INTO bootstrap_steps ({', '.join(cols)}) VALUES ({','.join('?' for _ in cols)})",
                    [ins[c] for c in cols],
                )

        valid_eg = {r["name"] for r in self.conn.execute("PRAGMA table_info(equipped_gear)").fetchall()} - {"id"}
        for row in snap.get("equipped_gear") or []:
            ins = {k: v for k, v in row.items() if k in valid_eg}
            if ins.get("slot") and ins.get("item_name"):
                cols = list(ins.keys())
                self.conn.execute(
                    f"INSERT OR REPLACE INTO equipped_gear ({', '.join(cols)}) VALUES ({','.join('?' for _ in cols)})",
                    [ins[c] for c in cols],
                )

        valid_co = {r["name"] for r in self.conn.execute("PRAGMA table_info(consumables)").fetchall()} - {"id"}
        for row in snap.get("consumables") or []:
            ins = {k: v for k, v in row.items() if k in valid_co}
            if ins.get("item_name"):
                cols = list(ins.keys())
                self.conn.execute(
                    f"INSERT INTO consumables ({', '.join(cols)}) VALUES ({','.join('?' for _ in cols)})",
                    [ins[c] for c in cols],
                )

        valid_qu = {r["name"] for r in self.conn.execute("PRAGMA table_info(quests)").fetchall()}
        for row in snap.get("quests") or []:
            ins = {k: v for k, v in row.items() if k in valid_qu}
            if ins.get("name"):
                cols = list(ins.keys())
                self.conn.execute(
                    f"INSERT OR REPLACE INTO quests ({', '.join(cols)}) VALUES ({','.join('?' for _ in cols)})",
                    [ins[c] for c in cols],
                )

        for k, v in (snap.get("scoped_kv") or {}).items():
            self.conn.execute(
                """
                INSERT INTO bot_kv (key, value_json, updated_at) VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET value_json = excluded.value_json, updated_at = excluded.updated_at
                """,
                (str(k), json.dumps(v), now),
            )
        self.conn.commit()
        self.set_kv("active_snapshot_char", ck)
        return {"restored": True, "reset": False, "char_key": ck}

    def switch_active_character_snapshot(self, next_char_name: Optional[str]) -> dict[str, Any]:
        """Save current character's state snapshot before switching singleton tables to next_char_name."""
        if not next_char_name or not str(next_char_name).strip():
            return {"switched": False, "reason": "no_char_name"}
        next_ck = self._normalize_char_key(next_char_name)
        cur_state = self.get_character_state()
        cur_name = str(cur_state.get("char_name") or "").strip()
        cur_snap_ck = str(self.get_kv("active_snapshot_char") or "").strip().lower()
        cur_ck = cur_snap_ck or (cur_name.lower() if cur_name else "")

        if cur_ck == next_ck and (not cur_name or cur_name.lower() == next_ck):
            self.set_kv("active_snapshot_char", next_ck)
            self.save_character_snapshot(next_char_name)
            return {"switched": False, "same_character": True, "char_key": next_ck}

        if cur_name:
            self.save_character_snapshot(cur_name)
        res = self.restore_character_snapshot(next_char_name, reset_if_missing=True)
        return {"switched": True, "previous_char_key": cur_ck, **res}

    def invalidate_edges_cache(self) -> None:
        self._edges_version += 1
        self._verified_edges_cache = None
        self._unified_edges_cache.clear()

    def upsert_room(
        self,
        vnum: int,
        title: str,
        area: str,
        description: Optional[str] = None,
        exits_raw: Optional[str] = None,
        sector: Optional[str] = None,
        items_seen: Optional[list[str]] = None,
        mobs_seen: Optional[list[str]] = None,
        raw_ansi_look: Optional[str] = None,
        visited: bool = True,
        is_synthetic_vnum: Optional[bool] = None,
        replace_mobs_seen: bool = False,
        provenance: str = "live_observation",
        verification_status: Optional[str] = None,
        cartobot_flags: Optional[str] = None,
        cartobot_visits: Optional[int] = None,
    ) -> str:
        room_key = f"{vnum}::{title}::{area}"
        now = utc_now_iso()
        items_json = json.dumps(items_seen) if items_seen is not None else "[]"
        mobs_json = json.dumps(mobs_seen) if mobs_seen is not None else "[]"
        syn_val = 1 if is_synthetic_vnum else 0
        syn_param = (1 if is_synthetic_vnum else 0) if is_synthetic_vnum is not None else None
        replace_mobs_flag = 1 if (replace_mobs_seen and mobs_seen is not None) else 0
        eff_prov = str(provenance or "live_observation")
        eff_ver = str(
            verification_status
            if verification_status is not None
            else ("unverified" if eff_prov == "cartobot_web" else "verified")
        )
        # Never allow a Cartobot web import to downgrade an empirically visited/verified room
        self.conn.execute(
            """
            INSERT INTO rooms (
                room_key, vnum, title, area, description, exits_raw, sector,
                items_seen_json, mobs_seen_json, raw_ansi_look, is_synthetic_vnum,
                visited, first_seen, last_seen, provenance, verification_status,
                cartobot_flags, cartobot_visits
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(room_key) DO UPDATE SET
                description = COALESCE(excluded.description, rooms.description),
                exits_raw = CASE
                    WHEN excluded.provenance = 'cartobot_web' AND rooms.visited = 1 THEN rooms.exits_raw
                    ELSE COALESCE(excluded.exits_raw, rooms.exits_raw)
                END,
                sector = COALESCE(excluded.sector, rooms.sector),
                items_seen_json = CASE WHEN excluded.items_seen_json != '[]' THEN excluded.items_seen_json ELSE rooms.items_seen_json END,
                mobs_seen_json = CASE WHEN ? = 1 OR excluded.mobs_seen_json != '[]' THEN excluded.mobs_seen_json ELSE rooms.mobs_seen_json END,
                raw_ansi_look = COALESCE(excluded.raw_ansi_look, rooms.raw_ansi_look),
                is_synthetic_vnum = CASE WHEN ? IS NOT NULL THEN ? ELSE rooms.is_synthetic_vnum END,
                visited = MAX(rooms.visited, excluded.visited),
                last_seen = excluded.last_seen,
                provenance = CASE
                    WHEN excluded.provenance = 'live_observation' OR excluded.visited = 1 THEN excluded.provenance
                    ELSE COALESCE(rooms.provenance, excluded.provenance)
                END,
                verification_status = CASE
                    WHEN rooms.verification_status = 'verified' AND excluded.provenance = 'cartobot_web' THEN 'verified'
                    WHEN excluded.verification_status = 'verified' OR excluded.visited = 1 THEN 'verified'
                    ELSE COALESCE(rooms.verification_status, excluded.verification_status)
                END,
                cartobot_flags = COALESCE(excluded.cartobot_flags, rooms.cartobot_flags),
                cartobot_visits = COALESCE(excluded.cartobot_visits, rooms.cartobot_visits)
            """,
            (
                room_key,
                vnum,
                title,
                area,
                description,
                exits_raw,
                sector,
                items_json,
                mobs_json,
                raw_ansi_look,
                syn_val,
                1 if visited else 0,
                now,
                now,
                eff_prov,
                eff_ver,
                cartobot_flags,
                cartobot_visits,
                replace_mobs_flag,
                syn_param,
                syn_param,
            ),
        )
        self.conn.commit()
        self.invalidate_edges_cache()
        return room_key

    def get_room(self, room_key: str) -> Optional[dict[str, Any]]:
        row = self.conn.execute(
            "SELECT * FROM rooms WHERE room_key = ?", (room_key,)
        ).fetchone()
        return dict(row) if row else None

    def get_rooms_by_vnum(self, vnum: int) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM rooms WHERE vnum = ?", (vnum,)
        ).fetchall()
        return [dict(r) for r in rows]

    def flag_room_dangerous(self, room_key: str, reason: str) -> None:
        self.conn.execute(
            "UPDATE rooms SET dangerous = 1, danger_reason = ? WHERE room_key = ?",
            (reason, room_key),
        )
        self.conn.commit()
        self.invalidate_edges_cache()

    def flag_room_aggro_on_entry(
        self,
        room_key: str,
        mob_name: str,
        *,
        mob_level: Optional[int] = None,
        reason: Optional[str] = None,
    ) -> None:
        why = reason or f"aggro_on_entry:{mob_name}"
        self.conn.execute(
            """
            UPDATE rooms
            SET aggro_on_entry = 1,
                dangerous = 1,
                danger_reason = COALESCE(?, danger_reason),
                aggro_mob_name = ?,
                aggro_mob_level = COALESCE(?, aggro_mob_level)
            WHERE room_key = ?
            """,
            (why, mob_name.strip(), int(mob_level) if mob_level is not None else None, room_key),
        )
        self.conn.commit()
        self.invalidate_edges_cache()

    @staticmethod
    def _norm_avoid_mob_name(mob_name: str) -> str:
        clean = _ANSI_STRIP_RE.sub("", str(mob_name or "")).strip().lower()
        clean = re.sub(r"^(?:a|an|the|some)\s+", "", clean).strip(" .!")
        return clean

    def flag_room_no_combat(self, room_key: Optional[str], reason: str = "no_combat_room") -> None:
        if not room_key:
            return
        cur = self.get_kv("no_combat_rooms")
        mapping = dict(cur) if isinstance(cur, dict) else {}
        mapping[str(room_key)] = str(reason or "no_combat_room")[:200]
        self.set_kv("no_combat_rooms", mapping)

    def is_room_no_combat(self, room_key: Optional[str]) -> bool:
        if not room_key:
            return False
        cur = self.get_kv("no_combat_rooms")
        return isinstance(cur, dict) and str(room_key) in cur

    def remove_mob_from_room(
        self,
        room_key: Optional[str],
        *,
        mob_name: Optional[str] = None,
        keyword: Optional[str] = None,
    ) -> bool:
        if not room_key:
            return False
        rm = self.get_room(str(room_key))
        if not rm or not rm.get("mobs_seen_json"):
            return False
        try:
            mobs = json.loads(rm["mobs_seen_json"])
        except Exception:
            return False
        if not isinstance(mobs, list):
            return False
        norm_target = self._norm_avoid_mob_name(mob_name or "")
        kw_low = str(keyword or "").strip().lower()
        kw_re = re.compile(rf"\b{re.escape(kw_low)}\b", re.IGNORECASE) if kw_low else None
        kept: list[Any] = []
        removed = False
        for entry in mobs:
            s_entry = str(entry)
            norm_e = self._norm_avoid_mob_name(s_entry)
            hit = False
            if norm_target and (norm_target == norm_e or norm_target in norm_e or norm_e in norm_target):
                hit = True
            elif kw_re and kw_re.search(s_entry):
                hit = True
            if hit:
                removed = True
            else:
                kept.append(entry)
        if not removed:
            return False
        self.conn.execute(
            "UPDATE rooms SET mobs_seen_json = ? WHERE room_key = ?",
            (json.dumps(kept), str(room_key)),
        )
        self.conn.commit()
        return True

    def resolve_room_for_vnum(self, vnum: int) -> Optional[dict[str, Any]]:
        """Return canonical room row matching *vnum*, preferring visited non-polluted entries."""
        rows = self.conn.execute(
            """
            SELECT * FROM rooms
            WHERE vnum = ?
            ORDER BY visited DESC, last_seen DESC, room_key ASC
            """,
            (int(vnum),),
        ).fetchall()
        if not rows:
            return None
        for r in rows:
            ttl = str(r["title"] or "").strip()
            if ttl and not ttl.lower().startswith(("you are ", "ok.", "coins:", "hp ")):
                return dict(r)
        return dict(rows[0])

    def cleanup_polluted_records(self) -> dict[str, int]:
        """Remove known non-mob prose artifacts, bogus quest/test ladder rows, and polluted room titles safely."""
        counts = {"mobs": 0, "ladder": 0, "rooms": 0}
        try:
            cur = self.conn.execute(
                """
                DELETE FROM mobs
                WHERE LENGTH(name) > 75
                   OR name LIKE '%. %'
                   OR LOWER(name) LIKE 'to %'
                   OR LOWER(name) LIKE '%you are carrying%'
                   OR LOWER(name) LIKE '%are recorded%'
                   OR LOWER(name) LIKE '%each time you kill%'
                """
            )
            counts["mobs"] = int(cur.rowcount or 0)
        except sqlite3.Error:
            pass
        try:
            cur = self.conn.execute(
                """
                DELETE FROM area_ladder
                WHERE LOWER(area) IN ('test', 'kill yigos', 'unknown', 'unknown area')
                   OR LOWER(area) LIKE 'kill %'
                """
            )
            counts["ladder"] = int(cur.rowcount or 0)
        except sqlite3.Error:
            pass
        try:
            cur = self.conn.execute(
                """
                DELETE FROM rooms
                WHERE LOWER(title) LIKE 'you are carrying%'
                   OR LOWER(title) LIKE 'you take a long thirst%'
                   OR LOWER(title) IN ('ok.', 'ok')
                """
            )
            counts["rooms"] = int(cur.rowcount or 0)
        except sqlite3.Error:
            pass
        try:
            cur = self.conn.execute(
                """
                DELETE FROM mob_drops
                WHERE LOWER(mob_name) = 'loriska'
                """
            )
            counts["mob_drops"] = int(cur.rowcount or 0)
        except sqlite3.Error:
            pass
        try:
            cur = self.conn.execute(
                """
                DELETE FROM items
                WHERE LOWER(COALESCE(origin_mob, '')) = 'loriska'
                   OR LOWER(name) = 'a pool of spilled blood'
                   OR name LIKE 'QP=%'
                """
            )
            counts["items"] = int(cur.rowcount or 0)
        except sqlite3.Error:
            pass
        self.invalidate_edges_cache()
        self.conn.commit()
        return counts

    def record_mob_flee_avoid(self, mob_name: str, flee_level: Optional[int]) -> None:
        key = self._norm_avoid_mob_name(mob_name)
        if not key:
            return
        cur = self.get_class_kv("flee_avoid_mobs")
        mapping = dict(cur) if isinstance(cur, dict) else {}
        mapping[key] = int(flee_level if flee_level is not None else 1)
        self.set_class_kv("flee_avoid_mobs", mapping)

    def is_mob_flee_avoided(self, mob_name: str, current_level: Optional[int]) -> bool:
        key = self._norm_avoid_mob_name(mob_name)
        if not key:
            return False
        cur = self.get_class_kv("flee_avoid_mobs")
        if not isinstance(cur, dict) or key not in cur:
            return False
        flee_lvl = int(cur[key])
        if current_level is None:
            return True
        return int(current_level) <= flee_lvl

    def record_mob_zero_xp(self, mob_name: str, player_level: Optional[int]) -> None:
        key = self._norm_avoid_mob_name(mob_name)
        if not key:
            return
        cur = self.get_class_kv("zero_xp_mobs")
        mapping = dict(cur) if isinstance(cur, dict) else {}
        mapping[key] = int(player_level if player_level is not None else 1)
        self.set_class_kv("zero_xp_mobs", mapping)

    def is_mob_zero_xp(self, mob_name: str, current_level: Optional[int]) -> bool:
        key = self._norm_avoid_mob_name(mob_name)
        if not key:
            return False
        cur = self.get_class_kv("zero_xp_mobs")
        if not isinstance(cur, dict) or key not in cur:
            return False
        rec_lvl = int(cur[key])
        if current_level is None:
            return True
        return int(current_level) >= rec_lvl

    def record_mob_permanent_avoid(self, mob_name: str, reason: str = "refused") -> None:
        key = self._norm_avoid_mob_name(mob_name)
        if not key:
            return
        cur = self.get_kv("permanent_avoid_mobs")
        mapping = dict(cur) if isinstance(cur, dict) else {}
        mapping[key] = str(reason or "refused")[:160]
        self.set_kv("permanent_avoid_mobs", mapping)

    def is_mob_permanently_avoided(self, mob_name: str) -> bool:
        key = self._norm_avoid_mob_name(mob_name)
        if not key:
            return False
        cur = self.get_kv("permanent_avoid_mobs")
        return isinstance(cur, dict) and key in cur

    def is_yigos_room(self, room_key: Optional[str]) -> bool:
        if not room_key:
            return False
        room = self.get_room(room_key)
        if not room:
            return False
        title_low = str(room.get("title") or "").lower()
        mobs_low = str(room.get("mobs_seen_json") or "").lower()
        return ("yigos" in title_low) or ("yigos" in mobs_low)

    def get_adjacent_room_keys(self, room_key: str) -> list[str]:
        rows = self.conn.execute(
            """
            SELECT DISTINCT to_room_key AS neighbor_key FROM room_exits
            WHERE from_room_key = ? AND to_room_key IS NOT NULL
            UNION
            SELECT DISTINCT from_room_key AS neighbor_key FROM room_exits
            WHERE to_room_key = ? AND from_room_key IS NOT NULL
            """,
            (room_key, room_key),
        ).fetchall()
        return [str(r["neighbor_key"]) for r in rows if r["neighbor_key"]]

    def is_room_adjacent_to_danger(self, room_key: Optional[str]) -> Optional[dict[str, Any]]:
        if not room_key:
            return None
        for nb_key in self.get_adjacent_room_keys(room_key):
            nb = self.get_room(nb_key)
            if nb and (nb.get("dangerous") or nb.get("aggro_on_entry")):
                return {
                    "neighbor_room_key": nb_key,
                    "danger_reason": nb.get("danger_reason"),
                    "aggro_on_entry": bool(nb.get("aggro_on_entry")),
                    "aggro_mob_name": nb.get("aggro_mob_name"),
                }
        return None

    def detect_vnum_reuse(self, vnum: int, title: str, area: str) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT room_key, title, area FROM rooms WHERE vnum = ? AND (title != ? OR area != ?)",
            (vnum, title, area),
        ).fetchall()
        return [dict(r) for r in rows]

    def upsert_room_exit(
        self,
        from_room_key: str,
        direction: str,
        to_room_key: Optional[str] = None,
        to_vnum: Optional[int] = None,
        door_name: Optional[str] = None,
        is_closed: bool = False,
        is_locked: bool = False,
        key_used: Optional[str] = None,
        is_secret: bool = False,
        discover_command: Optional[str] = None,
        verified: bool = False,
        blocked_reason: Optional[str] = None,
        *,
        clear_failure: bool = False,
        provenance: str = "live_observation",
        verification_status: Optional[str] = None,
        cartobot_to_vnum: Optional[int] = None,
        cartobot_locked: bool = False,
    ) -> None:
        eff_prov = str(provenance or "live_observation")
        if eff_prov == "cartobot_web":
            # Strictly never mark Cartobot-imported exits as locally verified.
            verified = False
        eff_ver_status = str(
            verification_status
            if verification_status is not None
            else ("verified" if verified else ("unverified" if eff_prov == "cartobot_web" else "observed"))
        )
        should_clear = bool(clear_failure or (verified and blocked_reason is None and not is_locked))
        fail_cat: Optional[str] = None
        fail_reason: Optional[str] = None
        fail_ev: Optional[str] = None
        fail_ts: Optional[float] = None
        fail_cd: Optional[float] = None
        fail_cnt: int = 0
        fail_perm: int = 0
        req_cond_json: Optional[str] = None
        eff_locked = is_locked
        eff_closed = is_closed
        if not should_clear and blocked_reason is not None:
            info = classify_exit_failure(blocked_reason, fallback_outcome="unknown_failure")
            fail_cat = str(info["category"])
            fail_reason = str(blocked_reason)
            fail_ev = str(info["evidence"])
            fail_ts = self._now_utc()
            cd_sec = float(info.get("default_cooldown_sec") or 0.0)
            fail_cd = (fail_ts + cd_sec) if (not info["is_permanent"] and cd_sec > 0) else None
            fail_cnt = 1
            fail_perm = 1 if info["is_permanent"] else 0
            req_cond_json = json.dumps(info.get("required_condition") or {}, sort_keys=True)
            eff_locked = bool(eff_locked or info.get("is_locked"))
            eff_closed = bool(eff_closed or info.get("is_closed"))

        if should_clear:
            self.conn.execute(
                """
                INSERT INTO room_exits (
                    from_room_key, direction, to_room_key, to_vnum, door_name,
                    is_closed, is_locked, key_used, is_secret, discover_command, verified,
                    blocked_reason, failure_category, failure_reason, failure_evidence,
                    failure_ts_utc, failure_cooldown_until_utc, failure_count, is_permanent,
                    required_condition_json, failure_context_json, last_probe_ts_utc,
                    provenance, verification_status, cartobot_to_vnum, cartobot_locked
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, NULL, NULL, NULL, NULL, 0, 0, NULL, NULL, NULL, ?, ?, ?, ?)
                ON CONFLICT(from_room_key, direction) DO UPDATE SET
                    to_room_key = COALESCE(excluded.to_room_key, room_exits.to_room_key),
                    to_vnum = COALESCE(excluded.to_vnum, room_exits.to_vnum),
                    door_name = COALESCE(excluded.door_name, room_exits.door_name),
                    is_closed = excluded.is_closed,
                    is_locked = excluded.is_locked,
                    key_used = COALESCE(excluded.key_used, room_exits.key_used),
                    is_secret = MAX(room_exits.is_secret, excluded.is_secret),
                    discover_command = COALESCE(excluded.discover_command, room_exits.discover_command),
                    verified = MAX(room_exits.verified, excluded.verified),
                    blocked_reason = NULL,
                    failure_category = NULL,
                    failure_reason = NULL,
                    failure_evidence = NULL,
                    failure_ts_utc = NULL,
                    failure_cooldown_until_utc = NULL,
                    failure_count = 0,
                    is_permanent = 0,
                    required_condition_json = NULL,
                    failure_context_json = NULL,
                    last_probe_ts_utc = NULL,
                    provenance = excluded.provenance,
                    verification_status = CASE
                        WHEN excluded.verified = 1 THEN 'verified'
                        ELSE COALESCE(room_exits.verification_status, excluded.verification_status)
                    END,
                    cartobot_to_vnum = COALESCE(excluded.cartobot_to_vnum, room_exits.cartobot_to_vnum),
                    cartobot_locked = MAX(room_exits.cartobot_locked, excluded.cartobot_locked)
                """,
                (
                    from_room_key,
                    direction.lower(),
                    to_room_key,
                    to_vnum,
                    door_name,
                    1 if eff_closed else 0,
                    1 if eff_locked else 0,
                    key_used,
                    1 if is_secret else 0,
                    discover_command,
                    1 if verified else 0,
                    eff_prov,
                    eff_ver_status,
                    cartobot_to_vnum,
                    1 if cartobot_locked else 0,
                ),
            )
        elif blocked_reason is not None:
            self.conn.execute(
                """
                INSERT INTO room_exits (
                    from_room_key, direction, to_room_key, to_vnum, door_name,
                    is_closed, is_locked, key_used, is_secret, discover_command, verified,
                    blocked_reason, failure_category, failure_reason, failure_evidence,
                    failure_ts_utc, failure_cooldown_until_utc, failure_count, is_permanent,
                    required_condition_json,
                    provenance, verification_status, cartobot_to_vnum, cartobot_locked
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(from_room_key, direction) DO UPDATE SET
                    to_room_key = COALESCE(excluded.to_room_key, room_exits.to_room_key),
                    to_vnum = COALESCE(excluded.to_vnum, room_exits.to_vnum),
                    door_name = COALESCE(excluded.door_name, room_exits.door_name),
                    is_closed = MAX(room_exits.is_closed, excluded.is_closed),
                    is_locked = MAX(room_exits.is_locked, excluded.is_locked),
                    key_used = COALESCE(excluded.key_used, room_exits.key_used),
                    is_secret = MAX(room_exits.is_secret, excluded.is_secret),
                    discover_command = COALESCE(excluded.discover_command, room_exits.discover_command),
                    verified = MAX(room_exits.verified, excluded.verified),
                    blocked_reason = excluded.blocked_reason,
                    failure_category = COALESCE(room_exits.failure_category, excluded.failure_category),
                    failure_reason = COALESCE(room_exits.failure_reason, excluded.failure_reason),
                    failure_evidence = COALESCE(room_exits.failure_evidence, excluded.failure_evidence),
                    failure_ts_utc = COALESCE(room_exits.failure_ts_utc, excluded.failure_ts_utc),
                    failure_cooldown_until_utc = COALESCE(room_exits.failure_cooldown_until_utc, excluded.failure_cooldown_until_utc),
                    failure_count = CASE WHEN room_exits.failure_count > 0 THEN room_exits.failure_count ELSE excluded.failure_count END,
                    is_permanent = CASE WHEN room_exits.failure_category IS NOT NULL THEN room_exits.is_permanent ELSE excluded.is_permanent END,
                    required_condition_json = COALESCE(room_exits.required_condition_json, excluded.required_condition_json),
                    provenance = CASE WHEN room_exits.verified = 1 THEN room_exits.provenance ELSE excluded.provenance END,
                    verification_status = CASE WHEN room_exits.verified = 1 THEN room_exits.verification_status ELSE excluded.verification_status END,
                    cartobot_to_vnum = COALESCE(excluded.cartobot_to_vnum, room_exits.cartobot_to_vnum),
                    cartobot_locked = MAX(room_exits.cartobot_locked, excluded.cartobot_locked)
                """,
                (
                    from_room_key,
                    direction.lower(),
                    to_room_key,
                    to_vnum,
                    door_name,
                    1 if eff_closed else 0,
                    1 if eff_locked else 0,
                    key_used,
                    1 if is_secret else 0,
                    discover_command,
                    1 if verified else 0,
                    blocked_reason,
                    fail_cat,
                    fail_reason,
                    fail_ev,
                    fail_ts,
                    fail_cd,
                    fail_cnt,
                    fail_perm,
                    req_cond_json,
                    eff_prov,
                    eff_ver_status,
                    cartobot_to_vnum,
                    1 if cartobot_locked else 0,
                ),
            )
        else:
            # Routine unverified `look` / exit-scan or Cartobot seed update: never overwrite stronger local live verification!
            self.conn.execute(
                """
                INSERT INTO room_exits (
                    from_room_key, direction, to_room_key, to_vnum, door_name,
                    is_closed, is_locked, key_used, is_secret, discover_command, verified, blocked_reason,
                    provenance, verification_status, cartobot_to_vnum, cartobot_locked
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, ?, ?)
                ON CONFLICT(from_room_key, direction) DO UPDATE SET
                    to_room_key = CASE
                        WHEN room_exits.verified = 1 AND excluded.provenance = 'cartobot_web' THEN room_exits.to_room_key
                        ELSE COALESCE(excluded.to_room_key, room_exits.to_room_key)
                    END,
                    to_vnum = CASE
                        WHEN room_exits.verified = 1 AND excluded.provenance = 'cartobot_web' THEN room_exits.to_vnum
                        ELSE COALESCE(excluded.to_vnum, room_exits.to_vnum)
                    END,
                    door_name = COALESCE(excluded.door_name, room_exits.door_name),
                    is_closed = CASE
                        WHEN room_exits.is_locked = 1 OR room_exits.failure_category IN ('locked_door', 'closed_door')
                        THEN MAX(room_exits.is_closed, excluded.is_closed)
                        ELSE excluded.is_closed
                    END,
                    is_locked = MAX(room_exits.is_locked, excluded.is_locked),
                    key_used = COALESCE(excluded.key_used, room_exits.key_used),
                    is_secret = MAX(room_exits.is_secret, excluded.is_secret),
                    discover_command = COALESCE(excluded.discover_command, room_exits.discover_command),
                    verified = CASE
                        WHEN excluded.provenance = 'cartobot_web' THEN room_exits.verified
                        ELSE MAX(room_exits.verified, excluded.verified)
                    END,
                    provenance = CASE
                        WHEN room_exits.verified = 1 AND excluded.provenance = 'cartobot_web' THEN room_exits.provenance
                        WHEN excluded.provenance = 'live_observation' THEN 'live_observation'
                        ELSE COALESCE(room_exits.provenance, excluded.provenance)
                    END,
                    verification_status = CASE
                        WHEN room_exits.verified = 1 THEN 'verified'
                        WHEN excluded.provenance = 'live_observation' THEN excluded.verification_status
                        ELSE COALESCE(room_exits.verification_status, excluded.verification_status)
                    END,
                    cartobot_to_vnum = COALESCE(excluded.cartobot_to_vnum, room_exits.cartobot_to_vnum),
                    cartobot_locked = MAX(room_exits.cartobot_locked, excluded.cartobot_locked)
                """,
                (
                    from_room_key,
                    direction.lower(),
                    to_room_key,
                    to_vnum,
                    door_name,
                    1 if eff_closed else 0,
                    1 if eff_locked else 0,
                    key_used,
                    1 if is_secret else 0,
                    discover_command,
                    1 if verified else 0,
                    eff_prov,
                    eff_ver_status,
                    cartobot_to_vnum,
                    1 if cartobot_locked else 0,
                ),
            )
        self.conn.commit()
        self.invalidate_edges_cache()

    @staticmethod
    def _normalize_character_snapshot_items(snapshot_kind: str, items: list[Any]) -> list[dict[str, str]]:
        normalized: list[dict[str, str]] = []
        for item in items or []:
            if isinstance(item, dict):
                row = {
                    str(k): str(v).strip()
                    for k, v in item.items()
                    if v is not None and str(v).strip()
                }
            else:
                value = str(item or "").strip()
                row = {"name": value} if value else {}
            if snapshot_kind == "inventory":
                name = row.get("name") or row.get("item_name") or ""
                if name:
                    normalized.append({"name": name, "keyword": row.get("keyword") or ""})
            elif snapshot_kind == "equipment":
                slot = str(row.get("slot") or "").strip().lower()
                name = row.get("item_name") or row.get("name") or ""
                if slot and name:
                    normalized.append({"slot": slot, "item_name": name})
        return sorted(
            normalized,
            key=lambda row: (
                row.get("slot", ""),
                row.get("name", row.get("item_name", "")).casefold(),
                row.get("keyword", "").casefold(),
            ),
        )

    def record_character_snapshot(
        self,
        snapshot_kind: str,
        items: list[Any],
        *,
        evidence_source: str,
        raw_response: str,
    ) -> dict[str, Any]:
        """Persist authoritative per-character observations without inferring event causes."""
        kind = str(snapshot_kind or "").strip().lower()
        if kind not in ("inventory", "equipment"):
            raise ValueError("snapshot_kind must be 'inventory' or 'equipment'")
        state = self.get_character_state()
        character_name = str(state.get("char_name") or "").strip()
        if not character_name:
            return {"recorded": False, "reason": "character_identity_missing"}
        character_key = character_name.casefold()
        source = str(evidence_source or "").strip()
        if not source:
            raise ValueError("evidence_source is required")
        response_text = str(raw_response or "")
        response_sha256 = hashlib.sha256(response_text.encode("utf-8")).hexdigest()
        normalized = self._normalize_character_snapshot_items(kind, items)
        items_json = json.dumps(normalized, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        observed_at = datetime.now(timezone.utc).isoformat()
        previous = self.conn.execute(
            "SELECT snapshot_id,items_json FROM character_inventory_snapshots "
            "WHERE character_key=? AND snapshot_kind=? ORDER BY snapshot_id DESC LIMIT 1",
            (character_key, kind),
        ).fetchone()
        try:
            cur = self.conn.execute(
                "INSERT INTO character_inventory_snapshots "
                "(character_key,character_name,snapshot_kind,observed_at_utc,evidence_source,"
                "response_sha256,items_json,item_count) VALUES(?,?,?,?,?,?,?,?)",
                (character_key, character_name, kind, observed_at, source, response_sha256,
                 items_json, len(normalized)),
            )
        except sqlite3.IntegrityError:
            existing = self.conn.execute(
                "SELECT snapshot_id FROM character_inventory_snapshots "
                "WHERE character_key=? AND snapshot_kind=? AND response_sha256=?",
                (character_key, kind, response_sha256),
            ).fetchone()
            return {
                "recorded": False, "duplicate": True,
                "snapshot_id": int(existing[0]) if existing else None,
                "response_sha256": response_sha256,
            }
        snapshot_id = int(cur.lastrowid)
        delta: dict[str, Any] = {"added": [], "removed": [], "changed": []}
        if previous is not None:
            before = json.loads(str(previous["items_json"] or "[]"))
            if kind == "inventory":
                def counts(rows: list[dict[str, str]]) -> dict[tuple[str, str], int]:
                    result: dict[tuple[str, str], int] = {}
                    for row in rows:
                        key = (str(row.get("name") or "").casefold(),
                               str(row.get("keyword") or "").casefold())
                        result[key] = result.get(key, 0) + 1
                    return result
                before_counts, after_counts = counts(before), counts(normalized)
                for key in sorted(set(before_counts) | set(after_counts)):
                    difference = after_counts.get(key, 0) - before_counts.get(key, 0)
                    if difference > 0:
                        delta["added"].append({
                            "name": key[0], "keyword": key[1], "quantity": difference
                        })
                    elif difference < 0:
                        delta["removed"].append({
                            "name": key[0], "keyword": key[1], "quantity": -difference
                        })
            else:
                before_slots = {row["slot"]: row["item_name"] for row in before}
                after_slots = {row["slot"]: row["item_name"] for row in normalized}
                for slot in sorted(set(before_slots) | set(after_slots)):
                    old_name, new_name = before_slots.get(slot), after_slots.get(slot)
                    if old_name != new_name:
                        delta["changed"].append({
                            "slot": slot, "before": old_name, "after": new_name
                        })
        self.conn.commit()
        has_delta = any(delta.values())
        if has_delta:
            self.conn.execute(
                "INSERT INTO character_inventory_events "
                "(snapshot_id,character_key,character_name,snapshot_kind,event_kind,item_name,"
                "quantity_delta,observed_at_utc,evidence_source,response_sha256,details_json) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (snapshot_id, character_key, character_name, kind,
                 f"{kind}_snapshot_delta", None, 0, observed_at, source, response_sha256,
                 json.dumps(delta, ensure_ascii=False, sort_keys=True)),
            )
            self.conn.commit()
        return {
            "recorded": True, "snapshot_id": snapshot_id,
            "character_key": character_key, "snapshot_kind": kind,
            "response_sha256": response_sha256, "item_count": len(normalized),
            "delta": delta, "event_recorded": has_delta,
            "event_kind": f"{kind}_snapshot_delta" if has_delta else None,
            "causal_event_attribution": False,
        }

    def get_character_snapshots(
        self, character_name: str, *, snapshot_kind: Optional[str] = None, limit: int = 20
    ) -> list[dict[str, Any]]:
        key = str(character_name or "").strip().casefold()
        clauses, args = ["character_key=?"], [key]
        if snapshot_kind is not None:
            clauses.append("snapshot_kind=?")
            args.append(str(snapshot_kind).strip().lower())
        args.append(max(1, min(int(limit), 200)))
        rows = self.conn.execute(
            "SELECT * FROM character_inventory_snapshots WHERE "
            + " AND ".join(clauses) + " ORDER BY snapshot_id DESC LIMIT ?",
            tuple(args),
        ).fetchall()
        return [dict(row) for row in rows]

    def get_character_inventory_events(
        self, character_name: str, *, snapshot_kind: Optional[str] = None, limit: int = 50
    ) -> list[dict[str, Any]]:
        key = str(character_name or "").strip().casefold()
        clauses, args = ["character_key=?"], [key]
        if snapshot_kind is not None:
            clauses.append("snapshot_kind=?")
            args.append(str(snapshot_kind).strip().lower())
        args.append(max(1, min(int(limit), 200)))
        rows = self.conn.execute(
            "SELECT * FROM character_inventory_events WHERE "
            + " AND ".join(clauses) + " ORDER BY event_id DESC LIMIT ?",
            tuple(args),
        ).fetchall()
        result = []
        for row in rows:
            item = dict(row)
            try:
                item["details"] = json.loads(item.pop("details_json") or "{}")
            except (TypeError, ValueError):
                item["details"] = {}
            result.append(item)
        return result

    def set_inventory_snapshot(self, items: list[Any]) -> None:
        normalized: list[dict[str, str]] = []
        for it in items:
            if isinstance(it, dict):
                name = str(it.get("name") or "").strip()
                kw = str(it.get("keyword") or "").strip()
            else:
                name = str(it or "").strip()
                kw = ""
            if name:
                normalized.append({"name": name, "keyword": kw})
        self.set_kv("inventory_items", normalized)

    def get_inventory_snapshot(self) -> list[dict[str, str]]:
        raw = self.get_kv("inventory_items", [])
        if not isinstance(raw, list):
            return []
        out: list[dict[str, str]] = []
        for it in raw:
            if isinstance(it, dict) and it.get("name"):
                out.append({"name": str(it["name"]), "keyword": str(it.get("keyword") or "")})
            elif isinstance(it, str) and it.strip():
                out.append({"name": it.strip(), "keyword": ""})
        return out

    def get_exit_evaluation_context(self) -> dict[str, Any]:
        """Collect current character, inventory/key, quest, alignment, and ability snapshot."""
        st = self.get_character_state()
        held_names: set[str] = set()
        key_names: set[str] = set()

        def _add_item(name: Optional[str], kw: Optional[str] = None, *, force_key: bool = False) -> None:
            for s in (name, kw):
                if s and str(s).strip():
                    low = re.sub(r"\s+", " ", str(s).strip().lower())
                    held_names.add(low)
                    if force_key or _EXIT_KEY_WORD_RE.search(low):
                        key_names.add(low)

        for it in self.get_inventory_snapshot():
            _add_item(it.get("name"), it.get("keyword"))
        for r in self.conn.execute("SELECT item_name, keyword, reason FROM item_keep").fetchall():
            _add_item(r["item_name"], r["keyword"], force_key=True)
        for r in self.conn.execute("SELECT item_name, keyword FROM equipped_gear").fetchall():
            _add_item(r["item_name"], r["keyword"])
        for r in self.conn.execute(
            "SELECT item_name, keyword, role, kind FROM consumables WHERE count > 0"
        ).fetchall():
            is_key_role = str(r["role"] or "").lower() in ("key", "pass", "travel", "quest")
            _add_item(r["item_name"], r["keyword"], force_key=is_key_role)

        held_sorted = sorted(held_names)
        key_sorted = sorted(key_names)

        quests_rows = self.conn.execute(
            "SELECT name, status, current_step_index FROM quests ORDER BY name ASC"
        ).fetchall()
        quest_entries = [
            f"{str(r['name']).strip().lower()}:{str(r['status']).strip().lower()}:{int(r['current_step_index'] or 0)}"
            for r in quests_rows
        ]
        completed_quests = sorted(
            str(r["name"]).strip().lower()
            for r in quests_rows
            if str(r["status"] or "").strip().lower() in ("completed", "turned_in", "done")
        )

        abilities_set: set[str] = set()
        for r in self.conn.execute(
            "SELECT skill_name, current_pct FROM character_skills WHERE current_pct > 0"
        ).fetchall():
            s = str(r["skill_name"] or "").strip().lower()
            if s:
                abilities_set.add(s)
        for b_key in ("active_buffs", "active_debuffs"):
            raw_b = self.get_kv(b_key, [])
            if isinstance(raw_b, list):
                for entry in raw_b:
                    s = str(entry or "").strip().lower()
                    if s:
                        abilities_set.add(s)
        abilities_sorted = sorted(abilities_set)

        def _sig(items: list[str]) -> str:
            return hashlib.sha1("\n".join(items).encode("utf-8")).hexdigest()[:16]

        raw_align_ctx = st.get("alignment")
        try:
            align_int_ctx = int(raw_align_ctx) if raw_align_ctx is not None else None
        except (TypeError, ValueError):
            align_int_ctx = None

        return {
            "level": int(st["level"]) if st.get("level") is not None else None,
            "class_name": str(st.get("class_name") or "").strip().lower() or None,
            "race": str(st.get("race") or "").strip().lower() or None,
            "alignment": align_int_ctx,
            "order_member": int(st.get("order_member") or 0),
            "order_name": str(st.get("order_name") or "").strip().lower() or None,
            "position": str(st.get("position") or "").strip().lower() or None,
            "in_combat": int(st.get("in_combat") or 0),
            "hp_cur": int(st["hp_cur"]) if st.get("hp_cur") is not None else None,
            "hp_max": int(st["hp_max"]) if st.get("hp_max") is not None else None,
            "mv_cur": int(st["mv_cur"]) if st.get("mv_cur") is not None else None,
            "mv_max": int(st["mv_max"]) if st.get("mv_max") is not None else None,
            "held_items": held_sorted,
            "key_items": key_sorted,
            "inventory_sig": _sig(held_sorted),
            "key_items_sig": _sig(key_sorted),
            "quests_sig": _sig(quest_entries),
            "completed_quests": completed_quests,
            "abilities": abilities_sorted,
            "abilities_sig": _sig(abilities_sorted),
        }

    @staticmethod
    def _context_has_item(ctx: dict[str, Any], item_hint: str, tokens: list[str]) -> bool:
        hint_low = str(item_hint or "").strip().lower()
        held = [str(x).lower() for x in (ctx.get("held_items") or [])]
        if not held:
            return False
        synonym_groups: list[set[str]] = [
            {"boat", "raft", "canoe", "skiff", "ferry", "vessel"},
            {"torch", "lantern", "light"},
        ]
        # Direct substring match
        if hint_low and any(hint_low in h for h in held):
            return True
        # Synonym group match when hint is one of them
        for grp in synonym_groups:
            if hint_low in grp:
                for h in held:
                    h_words = set(re.findall(r"[a-z0-9]+", h))
                    if h_words & grp:
                        return True
        # All significant tokens present inside one held item string
        if tokens:
            for h in held:
                h_words = set(re.findall(r"[a-z0-9]+", h))
                if all((t in h or t in h_words) for t in tokens):
                    return True
        return False

    @staticmethod
    def _context_has_ability(ctx: dict[str, Any], ability_hint: Optional[str]) -> bool:
        abilities = [str(a).lower() for a in (ctx.get("abilities") or [])]
        if ability_hint == "fly":
            return any(tok in a for a in abilities for tok in ("fly", "flight", "levitate"))
        if ability_hint == "swim":
            if any(tok in a for a in abilities for tok in ("swim", "water breathing", "water walk", "fly", "flight")):
                return True
            held = [str(h).lower() for h in (ctx.get("held_items") or [])]
            return any(tok in h for h in held for tok in ("boat", "raft", "canoe", "gills"))
        return False

    @staticmethod
    def _context_matches_alignment(ctx: dict[str, Any], align_req: Optional[str]) -> Optional[bool]:
        align = ctx.get("alignment")
        if align is None or not align_req:
            return None
        val = int(align)
        if align_req == "good":
            return val >= 350
        if align_req == "evil":
            return val <= -350
        if align_req == "neutral":
            return -350 < val < 350
        return None

    def record_exit_failure(
        self,
        from_room_key: str,
        direction: str,
        lines_or_text: str | list[str],
        *,
        fallback_outcome: Optional[str] = None,
        now_utc: Optional[float] = None,
        reason_override: Optional[str] = None,
        is_closed: Optional[bool] = None,
        is_locked: Optional[bool] = None,
        keep_blocked_reason_null: Optional[bool] = None,
    ) -> dict[str, Any]:
        """Classify and persist an exit movement failure with UTC timestamp and state context."""
        eff_now = float(now_utc) if now_utc is not None else self._now_utc()
        dir_low = direction.strip().lower()
        info = classify_exit_failure(lines_or_text, fallback_outcome=fallback_outcome)
        cat = str(info["category"])
        reason = reason_override or str(info["reason"])
        evidence = str(info["evidence"])
        is_perm = 1 if info["is_permanent"] else 0
        eff_closed = bool(is_closed) if is_closed is not None else bool(info.get("is_closed"))
        eff_locked = bool(is_locked) if is_locked is not None else bool(info.get("is_locked"))
        door_name = info.get("door_name")
        req_cond = dict(info.get("required_condition") or {})
        ctx = self.get_exit_evaluation_context()

        existing = self.get_room_exit(from_room_key, dir_low)
        prev_cnt = int(existing.get("failure_count") or 0) if existing else 0
        new_cnt = prev_cnt + 1

        # Protect previously walked exits from a single lag-induced permanent block
        walked_cnt = int(existing.get("walked_count") or 0) if existing else 0
        if walked_cnt > 0 and (is_perm or cat == "permanent_blocked"):
            is_perm = 0
            cat = "temporary_failure"
            reason = reason_override or "walked_exit_refusal_cooldown"
            blocked_val = None
            base_cd = 60.0
        else:
            # Keep blocked_reason NULL for temporary_failure so transient move failures never block retries unconditionally
            if keep_blocked_reason_null is None:
                blocked_val = None if cat == "temporary_failure" else reason
            else:
                blocked_val = None if keep_blocked_reason_null else reason
            base_cd = float(info.get("default_cooldown_sec") or 0.0)

        if not is_perm and base_cd > 0.0:
            scale = min(4, 2 ** max(0, new_cnt - 1)) if cat == "temporary_failure" else min(2, max(1, new_cnt))
            cd_until: Optional[float] = eff_now + (base_cd * scale)
        else:
            cd_until = None

        self.conn.execute(
            """
            INSERT INTO room_exits (
                from_room_key, direction, door_name, is_closed, is_locked,
                blocked_reason, failure_category, failure_reason, failure_evidence,
                failure_ts_utc, failure_cooldown_until_utc, failure_count,
                is_permanent, required_condition_json, failure_context_json,
                last_probe_ts_utc
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(from_room_key, direction) DO UPDATE SET
                door_name = COALESCE(excluded.door_name, room_exits.door_name),
                is_closed = MAX(room_exits.is_closed, excluded.is_closed),
                is_locked = CASE
                    WHEN excluded.failure_category = 'locked_door' THEN 1
                    WHEN excluded.failure_category = 'closed_door' THEN 0
                    ELSE MAX(room_exits.is_locked, excluded.is_locked)
                END,
                blocked_reason = excluded.blocked_reason,
                failure_category = excluded.failure_category,
                failure_reason = excluded.failure_reason,
                failure_evidence = excluded.failure_evidence,
                failure_ts_utc = excluded.failure_ts_utc,
                failure_cooldown_until_utc = excluded.failure_cooldown_until_utc,
                failure_count = ?,
                is_permanent = excluded.is_permanent,
                required_condition_json = excluded.required_condition_json,
                failure_context_json = excluded.failure_context_json,
                last_probe_ts_utc = excluded.last_probe_ts_utc
            """,
            (
                from_room_key,
                dir_low,
                door_name,
                1 if eff_closed else 0,
                1 if eff_locked else 0,
                blocked_val,
                cat,
                reason,
                evidence,
                eff_now,
                cd_until,
                new_cnt,
                is_perm,
                json.dumps(req_cond, sort_keys=True),
                json.dumps(ctx, sort_keys=True),
                eff_now,
                new_cnt,
            ),
        )
        self.conn.commit()
        self.invalidate_edges_cache()
        return {
            "category": cat,
            "reason": reason,
            "evidence": evidence,
            "is_permanent": bool(is_perm),
            "is_closed": eff_closed,
            "is_locked": eff_locked,
            "blocked_reason": blocked_val,
            "failure_ts_utc": eff_now,
            "failure_cooldown_until_utc": cd_until,
            "failure_count": new_cnt,
            "required_condition": req_cond,
        }

    def clear_exit_failure(self, from_room_key: str, direction: str) -> None:
        """Clear stored exit failure/lock metadata once traversed or opened."""
        self.conn.execute(
            """
            UPDATE room_exits SET
                is_closed = 0,
                is_locked = 0,
                blocked_reason = NULL,
                failure_category = NULL,
                failure_reason = NULL,
                failure_evidence = NULL,
                failure_ts_utc = NULL,
                failure_cooldown_until_utc = NULL,
                failure_count = 0,
                is_permanent = 0,
                required_condition_json = NULL,
                failure_context_json = NULL,
                last_probe_ts_utc = NULL
            WHERE from_room_key = ? AND direction = ?
            """,
            (from_room_key, direction.strip().lower()),
        )
        self.conn.commit()
        self.invalidate_edges_cache()

    def evaluate_exit_reprobe(
        self,
        exit_row: dict[str, Any],
        *,
        context: Optional[dict[str, Any]] = None,
        now_utc: Optional[float] = None,
    ) -> dict[str, Any]:
        """Decide whether a blocked/conditional exit should be reconsidered now."""
        eff_now = float(now_utc) if now_utc is not None else self._now_utc()
        cat = str(exit_row.get("failure_category") or "").strip().lower()
        blocked_reason = exit_row.get("blocked_reason")
        is_locked = bool(exit_row.get("is_locked"))
        is_perm = bool(exit_row.get("is_permanent"))

        if not cat and (blocked_reason or is_locked):
            inferred = classify_exit_failure(
                str(blocked_reason or ("is_locked" if is_locked else "")),
                fallback_outcome="unknown_failure",
            )
            cat = str(inferred["category"])
            is_perm = bool(inferred["is_permanent"])

        if not cat and not blocked_reason and not is_locked:
            return {
                "should_reprobe": True,
                "trigger": "open",
                "reason": "open",
                "is_permanent": False,
                "category": "",
            }

        if is_perm or cat == "permanent_blocked":
            return {
                "should_reprobe": False,
                "trigger": None,
                "reason": f"permanent:{blocked_reason or cat}",
                "is_permanent": True,
                "category": "permanent_blocked",
            }

        if cat == "closed_door":
            return {
                "should_reprobe": True,
                "trigger": "closed_door",
                "reason": "closed_door",
                "is_permanent": False,
                "category": "closed_door",
            }

        ctx = context if context is not None else self.get_exit_evaluation_context()
        fail_ctx: dict[str, Any] = {}
        raw_ctx = exit_row.get("failure_context_json")
        if isinstance(raw_ctx, str) and raw_ctx.strip():
            try:
                fail_ctx = json.loads(raw_ctx)
            except Exception:
                fail_ctx = {}
        req_cond: dict[str, Any] = {}
        raw_req = exit_row.get("required_condition_json")
        if isinstance(raw_req, str) and raw_req.strip():
            try:
                req_cond = json.loads(raw_req)
            except Exception:
                req_cond = {}

        cd_until = valid_utc_epoch(exit_row.get("failure_cooldown_until_utc"))
        cd_expired = bool(cd_until is not None and eff_now >= cd_until)

        if cat == "temporary_failure":
            cond_need = str(req_cond.get("need") or "")
            if cond_need == "mv":
                cur_mv = ctx.get("mv_cur")
                old_mv = fail_ctx.get("mv_cur")
                if cur_mv is not None and (old_mv is None or cur_mv >= max(15, int(old_mv) + 15)):
                    return {
                        "should_reprobe": True,
                        "trigger": "state_change:vitals_mv",
                        "reason": "mv_recovered",
                        "is_permanent": False,
                        "category": cat,
                    }
            elif cond_need == "position":
                cur_pos = ctx.get("position")
                if cur_pos == "standing" and fail_ctx.get("position") != "standing":
                    return {
                        "should_reprobe": True,
                        "trigger": "state_change:position",
                        "reason": "position_standing",
                        "is_permanent": False,
                        "category": cat,
                    }
            elif cond_need == "combat":
                if ctx.get("in_combat") == 0 and fail_ctx.get("in_combat") == 1:
                    return {
                        "should_reprobe": True,
                        "trigger": "state_change:ooc",
                        "reason": "combat_ended",
                        "is_permanent": False,
                        "category": cat,
                    }
            if cd_expired:
                return {
                    "should_reprobe": True,
                    "trigger": "cooldown_expired",
                    "reason": "temporary_cooldown_expired",
                    "is_permanent": False,
                    "category": cat,
                }
            return {
                "should_reprobe": False,
                "trigger": None,
                "reason": f"temporary_cooldown:{blocked_reason or exit_row.get('failure_reason') or cat}",
                "is_permanent": False,
                "category": cat,
            }

        if cat == "missing_key_or_item":
            item_hint = str(req_cond.get("item_hint") or "").strip()
            tokens = [str(t) for t in (req_cond.get("tokens") or [])]
            if item_hint or tokens:
                has_now = self._context_has_item(ctx, item_hint, tokens)
                had_before = self._context_has_item(fail_ctx, item_hint, tokens) if fail_ctx else False
                if has_now and not had_before:
                    return {
                        "should_reprobe": True,
                        "trigger": f"state_change:item_{item_hint or 'required'}",
                        "reason": f"acquired:{item_hint}",
                        "is_permanent": False,
                        "category": cat,
                    }
                if (
                    item_hint in ("boat", "raft", "canoe", "skiff")
                    and self._context_has_ability(ctx, "swim")
                    and not self._context_has_ability(fail_ctx, "swim")
                ):
                    return {
                        "should_reprobe": True,
                        "trigger": "state_change:ability_water",
                        "reason": "ability_water_gained",
                        "is_permanent": False,
                        "category": cat,
                    }
            else:
                if fail_ctx and ctx.get("key_items_sig") != fail_ctx.get("key_items_sig"):
                    return {
                        "should_reprobe": True,
                        "trigger": "state_change:key_items",
                        "reason": "key_inventory_changed",
                        "is_permanent": False,
                        "category": cat,
                    }
            return {
                "should_reprobe": False,
                "trigger": None,
                "reason": f"missing_item:{item_hint or blocked_reason or cat}",
                "is_permanent": False,
                "category": cat,
            }

        if cat == "locked_door":
            item_hint = str(req_cond.get("item_hint") or "").strip()
            tokens = [str(t) for t in (req_cond.get("tokens") or [])]
            if item_hint:
                has_now = self._context_has_item(ctx, item_hint, tokens)
                had_before = self._context_has_item(fail_ctx, item_hint, tokens) if fail_ctx else False
                if has_now and not had_before:
                    return {
                        "should_reprobe": True,
                        "trigger": f"state_change:key_{item_hint}",
                        "reason": f"acquired:{item_hint}",
                        "is_permanent": False,
                        "category": cat,
                    }
            else:
                if fail_ctx and ctx.get("key_items_sig") != fail_ctx.get("key_items_sig"):
                    # Only trigger if new key-like items were added (not just removed)
                    old_keys = set(fail_ctx.get("key_items") or [])
                    new_keys = set(ctx.get("key_items") or [])
                    if new_keys - old_keys:
                        return {
                            "should_reprobe": True,
                            "trigger": "state_change:key_items",
                            "reason": "new_key_acquired",
                            "is_permanent": False,
                            "category": cat,
                        }
                elif not fail_ctx and (ctx.get("key_items") or []):
                    return {
                        "should_reprobe": True,
                        "trigger": "state_change:key_items",
                        "reason": "key_present_for_legacy_lock",
                        "is_permanent": False,
                        "category": cat,
                    }
            # Lock-bypass spells/skills (pass door, knock, pick lock)
            lock_abilities = {"pass door", "knock", "pick lock"}
            cur_ab = set(ctx.get("abilities") or []) & lock_abilities
            old_ab = set(fail_ctx.get("abilities") or []) & lock_abilities
            if cur_ab - old_ab:
                return {
                    "should_reprobe": True,
                    "trigger": "state_change:lock_ability",
                    "reason": "lock_bypass_ability_gained",
                    "is_permanent": False,
                    "category": cat,
                }
            if cd_expired:
                return {
                    "should_reprobe": True,
                    "trigger": "cooldown_expired",
                    "reason": "locked_cooldown_expired",
                    "is_permanent": False,
                    "category": cat,
                }
            return {
                "should_reprobe": False,
                "trigger": None,
                "reason": f"locked:{blocked_reason or 'is_locked'}",
                "is_permanent": False,
                "category": cat,
            }

        if cat == "conditional_restriction":
            kind = str(req_cond.get("kind") or "")
            if kind == "level":
                min_lvl = req_cond.get("min_level")
                cur_lvl = ctx.get("level")
                old_lvl = fail_ctx.get("level")
                if min_lvl is not None:
                    if cur_lvl is not None and int(cur_lvl) >= int(min_lvl) and (
                        old_lvl is None or int(old_lvl) < int(min_lvl)
                    ):
                        return {
                            "should_reprobe": True,
                            "trigger": "state_change:level",
                            "reason": f"level_reached_{min_lvl}",
                            "is_permanent": False,
                            "category": cat,
                        }
                elif cur_lvl is not None and old_lvl is not None and int(cur_lvl) > int(old_lvl):
                    return {
                        "should_reprobe": True,
                        "trigger": "state_change:level",
                        "reason": "level_increased",
                        "is_permanent": False,
                        "category": cat,
                    }
                return {
                    "should_reprobe": False,
                    "trigger": None,
                    "reason": f"level_restriction:{min_lvl or '?'}",
                    "is_permanent": False,
                    "category": cat,
                }
            if kind == "quest":
                if fail_ctx and ctx.get("quests_sig") != fail_ctx.get("quests_sig"):
                    return {
                        "should_reprobe": True,
                        "trigger": "state_change:quest",
                        "reason": "quest_progressed",
                        "is_permanent": False,
                        "category": cat,
                    }
                return {
                    "should_reprobe": False,
                    "trigger": None,
                    "reason": "quest_restriction",
                    "is_permanent": False,
                    "category": cat,
                }
            if kind == "alignment":
                align_req = req_cond.get("align_req")
                now_ok = self._context_matches_alignment(ctx, align_req)
                old_ok = self._context_matches_alignment(fail_ctx, align_req) if fail_ctx else None
                if align_req and now_ok is True and old_ok is not True:
                    return {
                        "should_reprobe": True,
                        "trigger": f"state_change:alignment_{align_req}",
                        "reason": f"alignment_{align_req}_satisfied",
                        "is_permanent": False,
                        "category": cat,
                    }
                if (
                    not align_req
                    and fail_ctx
                    and ctx.get("alignment") is not None
                    and fail_ctx.get("alignment") is not None
                    and abs(int(ctx["alignment"]) - int(fail_ctx["alignment"])) >= 100
                ):
                    return {
                        "should_reprobe": True,
                        "trigger": "state_change:alignment",
                        "reason": "alignment_shifted",
                        "is_permanent": False,
                        "category": cat,
                    }
                return {
                    "should_reprobe": False,
                    "trigger": None,
                    "reason": f"alignment_restriction:{align_req or 'shift'}",
                    "is_permanent": False,
                    "category": cat,
                }
            if kind == "class_or_order":
                old_tuple = (
                    fail_ctx.get("class_name"),
                    fail_ctx.get("race"),
                    fail_ctx.get("order_member"),
                    fail_ctx.get("order_name"),
                )
                now_tuple = (
                    ctx.get("class_name"),
                    ctx.get("race"),
                    ctx.get("order_member"),
                    ctx.get("order_name"),
                )
                if fail_ctx and now_tuple != old_tuple:
                    return {
                        "should_reprobe": True,
                        "trigger": "state_change:class_or_order",
                        "reason": "class_or_order_changed",
                        "is_permanent": False,
                        "category": cat,
                    }
                return {
                    "should_reprobe": False,
                    "trigger": None,
                    "reason": "class_or_order_restriction",
                    "is_permanent": False,
                    "category": cat,
                }
            if kind == "ability":
                ab_hint = req_cond.get("ability_hint")
                has_now = self._context_has_ability(ctx, ab_hint)
                had_before = self._context_has_ability(fail_ctx, ab_hint) if fail_ctx else False
                if has_now and not had_before:
                    return {
                        "should_reprobe": True,
                        "trigger": f"state_change:ability_{ab_hint}",
                        "reason": f"ability_{ab_hint}_gained",
                        "is_permanent": False,
                        "category": cat,
                    }
                return {
                    "should_reprobe": False,
                    "trigger": None,
                    "reason": f"ability_restriction:{ab_hint}",
                    "is_permanent": False,
                    "category": cat,
                }
            if kind == "time":
                if cd_expired:
                    return {
                        "should_reprobe": True,
                        "trigger": "cooldown_expired",
                        "reason": "time_restriction_cooldown_expired",
                        "is_permanent": False,
                        "category": cat,
                    }
                return {
                    "should_reprobe": False,
                    "trigger": None,
                    "reason": "time_restriction",
                    "is_permanent": False,
                    "category": cat,
                }
            # Fallback generic conditional
            if fail_ctx and any(
                ctx.get(k) != fail_ctx.get(k)
                for k in ("level", "quests_sig", "alignment", "class_name", "order_member", "abilities_sig", "key_items_sig")
            ):
                return {
                    "should_reprobe": True,
                    "trigger": "state_change:progression",
                    "reason": "character_progression_changed",
                    "is_permanent": False,
                    "category": cat,
                }
            return {
                "should_reprobe": False,
                "trigger": None,
                "reason": f"conditional:{blocked_reason or cat}",
                "is_permanent": False,
                "category": cat,
            }

        # unknown_failure (never permanent): reconsider on progression/inventory change or cooldown expiry
        if fail_ctx and any(
            ctx.get(k) != fail_ctx.get(k)
            for k in ("level", "quests_sig", "alignment", "class_name", "order_member", "abilities_sig", "inventory_sig")
        ):
            return {
                "should_reprobe": True,
                "trigger": "state_change:unknown_exit_context",
                "reason": "context_changed_for_unknown_failure",
                "is_permanent": False,
                "category": "unknown_failure",
            }
        if cd_expired:
            return {
                "should_reprobe": True,
                "trigger": "cooldown_expired",
                "reason": "unknown_failure_cooldown_expired",
                "is_permanent": False,
                "category": "unknown_failure",
            }
        return {
            "should_reprobe": False,
            "trigger": None,
            "reason": f"unknown_cooldown:{blocked_reason or exit_row.get('failure_reason') or 'unknown_failure'}",
            "is_permanent": False,
            "category": "unknown_failure",
        }

    def get_room_exit(self, from_room_key: str, direction: str) -> Optional[dict[str, Any]]:
        row = self.conn.execute(
            "SELECT * FROM room_exits WHERE from_room_key = ? AND direction = ?",
            (from_room_key, direction.lower()),
        ).fetchone()
        return dict(row) if row else None

    def get_room_exits(self, from_room_key: str) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM room_exits WHERE from_room_key = ? ORDER BY direction ASC",
            (from_room_key,),
        ).fetchall()
        return [dict(r) for r in rows]

    def get_all_verified_edges(self) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            """
            SELECT e.*, r_to.area AS to_area, r_to.dangerous AS to_dangerous,
                   r_to.aggro_on_entry AS to_aggro_on_entry,
                   r_to.danger_reason AS to_danger_reason,
                   r_to.aggro_mob_name AS to_aggro_mob_name,
                   a.rec_min_level AS to_rec_min_level, a.avg_mob_level AS to_avg_mob_level
            FROM room_exits e
            LEFT JOIN rooms r_to ON e.to_room_key = r_to.room_key
            LEFT JOIN areas a ON r_to.area = a.name
            WHERE e.verified = 1 AND e.to_room_key IS NOT NULL
            """
        ).fetchall()
        return [dict(r) for r in rows]

    def get_verified_adjacency(
        self,
    ) -> tuple[dict[str, list[dict[str, Any]]], dict[str, dict[str, Any]]]:
        """Return edge-versioned cached `(adj_by_from_key, room_meta_by_key)` for fast routing."""
        if (
            self._verified_edges_cache is not None
            and self._verified_edges_cache[0] == self._edges_version
        ):
            return self._verified_edges_cache[1], self._verified_edges_cache[2]

        room_rows = self.conn.execute(
            """
            SELECT r.room_key, r.title, r.area, r.mobs_seen_json,
                   r.dangerous, r.aggro_on_entry, r.is_trap_pocket, r.is_hub_room,
                   r.quarantined_until_utc AS room_quarantined_until_utc,
                   a.rec_min_level, a.avg_mob_level,
                   a.recall_policy, a.escape_behavior,
                   a.quarantined_until_utc AS area_quarantined_until_utc
            FROM rooms r
            LEFT JOIN areas a ON LOWER(r.area) = LOWER(a.name)
            """
        ).fetchall()
        room_meta: dict[str, dict[str, Any]] = {}
        for r in room_rows:
            rk = str(r["room_key"])
            title_low = str(r["title"] or "").lower()
            mobs_low = str(r["mobs_seen_json"] or "").lower()
            room_meta[rk] = {
                "area": r["area"],
                "dangerous": int(r["dangerous"] or 0),
                "aggro_on_entry": int(r["aggro_on_entry"] or 0),
                "is_trap_pocket": int(r["is_trap_pocket"] or 0),
                "is_hub_room": int(r["is_hub_room"] or 0),
                "room_quarantined_until_utc": r["room_quarantined_until_utc"],
                "rec_min_level": r["rec_min_level"],
                "avg_mob_level": r["avg_mob_level"],
                "recall_policy": r["recall_policy"] or "unknown",
                "escape_behavior": r["escape_behavior"] or "unknown",
                "area_quarantined_until_utc": r["area_quarantined_until_utc"],
                "is_yigos": ("yigos" in title_low) or ("yigos" in mobs_low),
            }

        adj: dict[str, list[dict[str, Any]]] = {}
        edge_rows = self.conn.execute(
            """
            SELECT from_room_key, direction, to_room_key, is_closed, is_locked, blocked_reason,
                   failure_category, failure_reason, failure_ts_utc, failure_cooldown_until_utc,
                   failure_count, is_permanent, required_condition_json, failure_context_json,
                   last_probe_ts_utc, walked_count, one_way, climb_skill, requires_fly
            FROM room_exits
            WHERE verified = 1 AND to_room_key IS NOT NULL
            """
        ).fetchall()
        for er in edge_rows:
            fk = str(er["from_room_key"])
            tk = str(er["to_room_key"])
            to_meta = room_meta.get(tk) or {}
            edge_dict = {
                "from_room_key": fk,
                "direction": er["direction"],
                "to_room_key": tk,
                "is_closed": er["is_closed"],
                "is_locked": er["is_locked"],
                "blocked_reason": er["blocked_reason"],
                "failure_category": er["failure_category"],
                "failure_reason": er["failure_reason"],
                "failure_ts_utc": er["failure_ts_utc"],
                "failure_cooldown_until_utc": er["failure_cooldown_until_utc"],
                "failure_count": er["failure_count"],
                "is_permanent": er["is_permanent"],
                "required_condition_json": er["required_condition_json"],
                "failure_context_json": er["failure_context_json"],
                "last_probe_ts_utc": er["last_probe_ts_utc"],
                "walked_count": int(er["walked_count"] or 0),
                "one_way": int(er["one_way"] or 0),
                "climb_skill": int(er["climb_skill"] or 0),
                "requires_fly": int(er["requires_fly"] or 0),
                "to_area": to_meta.get("area"),
                "to_dangerous": to_meta.get("dangerous", 0),
                "to_aggro_on_entry": to_meta.get("aggro_on_entry", 0),
                "to_is_trap_pocket": to_meta.get("is_trap_pocket", 0),
                "to_room_quarantined_until_utc": to_meta.get("room_quarantined_until_utc"),
                "to_area_quarantined_until_utc": to_meta.get("area_quarantined_until_utc"),
                "to_rec_min_level": to_meta.get("rec_min_level"),
                "to_avg_mob_level": to_meta.get("avg_mob_level"),
            }
            adj.setdefault(fk, []).append(edge_dict)

        self._verified_edges_cache = (self._edges_version, adj, room_meta)
        return adj, room_meta

    def get_unexplored_frontiers(
        self,
        area: Optional[str] = None,
        *,
        now_utc: Optional[float] = None,
        include_reprobable: bool = False,
    ) -> list[dict[str, Any]]:
        """Query frontier exits across rooms (optionally including re-eligible conditional exits)."""
        params: list[Any] = []
        area_clause = ""
        if area:
            area_clause = "AND LOWER(r.area) = LOWER(?)"
            params.append(area.strip())
        if not include_reprobable:
            rows = self.conn.execute(
                f"""
                SELECT e.from_room_key AS room_key, e.direction, e.to_room_key, e.is_closed,
                       r.vnum AS from_vnum, r.title, r.area
                FROM room_exits e
                JOIN rooms r ON r.room_key = e.from_room_key
                WHERE e.verified = 0
                  AND e.blocked_reason IS NULL
                  AND e.is_locked = 0
                  AND r.dangerous = 0
                  AND r.aggro_on_entry = 0
                  {area_clause}
                ORDER BY r.area ASC, e.id ASC
                """,
                tuple(params),
            ).fetchall()
            return [dict(r) for r in rows]

        rows = self.conn.execute(
            f"""
            SELECT e.*, e.from_room_key AS room_key, r.vnum AS from_vnum, r.title, r.area
            FROM room_exits e
            JOIN rooms r ON r.room_key = e.from_room_key
            WHERE e.verified = 0
              AND COALESCE(e.is_permanent, 0) = 0
              AND r.dangerous = 0
              AND r.aggro_on_entry = 0
              {area_clause}
            ORDER BY r.area ASC, e.id ASC
            """,
            tuple(params),
        ).fetchall()
        eff_now = float(now_utc) if now_utc is not None else self._now_utc()
        ctx: Optional[dict[str, Any]] = None
        out: list[dict[str, Any]] = []
        for row in rows:
            d = dict(row)
            if not d.get("blocked_reason") and not d.get("is_locked") and not d.get("failure_category"):
                out.append(d)
                continue
            if ctx is None:
                ctx = self.get_exit_evaluation_context()
            rep = self.evaluate_exit_reprobe(d, context=ctx, now_utc=eff_now)
            if rep["should_reprobe"]:
                d["reprobe_trigger"] = rep.get("trigger")
                out.append(d)
        return out

    # ── Dedicated Research Character Creation State & Recovery ──────────────

    def upsert_character_creation(
        self,
        creation_id: str,
        *,
        char_name: str,
        profile_id: Optional[str] = None,
        sex: str = "M",
        chosen_class: str = "Ranger",
        chosen_race: str = "Half-Elf",
        chosen_alignment: str = "Neutral",
        optimization_reasoning: Optional[str] = None,
        evaluated_candidates: Optional[list[dict[str, Any]]] = None,
        stat_rolls_history: Optional[list[dict[str, Any]]] = None,
        accepted_stats: Optional[dict[str, Any]] = None,
        state: str = "planned",
        rerolls_done: Optional[int] = None,
        last_prompt: Optional[str] = None,
        raw_transcript: Optional[list[str]] = None,
        verified_score: Optional[dict[str, Any]] = None,
        error_reason: Optional[str] = None,
        completed: bool = False,
    ) -> dict[str, Any]:
        if state not in _VALID_CREATION_STATES:
            raise ValueError(f"Invalid character creation state: {state!r}")
        ck = self._normalize_char_key(char_name)
        existing = self.get_character_creation(ck)
        now = utc_now_iso()
        done_ts = now if (completed or state == "completed") else (existing or {}).get("completed_at")
        eff_id = (existing or {}).get("creation_id") or str(creation_id)
        eff_pid = str(profile_id or (existing or {}).get("profile_id") or ck)
        eff_reason = optimization_reasoning if optimization_reasoning is not None else (existing or {}).get("optimization_reasoning", "")
        eff_cands = evaluated_candidates if evaluated_candidates is not None else (existing or {}).get("evaluated_candidates", [])
        eff_rolls = stat_rolls_history if stat_rolls_history is not None else (existing or {}).get("stat_rolls_history", [])
        eff_acc = accepted_stats if accepted_stats is not None else (existing or {}).get("accepted_stats", {})
        eff_rerolls = int(rerolls_done if rerolls_done is not None else (existing or {}).get("rerolls_done", 0))
        eff_prompt = str(last_prompt if last_prompt is not None else (existing or {}).get("last_prompt", ""))[:300]
        eff_tx = list(raw_transcript if raw_transcript is not None else (existing or {}).get("raw_transcript", []))[-250:]
        eff_ver = verified_score if verified_score is not None else (existing or {}).get("verified_score", {})
        eff_err = error_reason if error_reason is not None else (existing or {}).get("error_reason")
        created_at = (existing or {}).get("created_at") or now
        self.conn.execute(
            """
            INSERT INTO research_character_creations (
                creation_id, char_key, char_name, profile_id, sex, chosen_class, chosen_race,
                chosen_alignment, optimization_reasoning, evaluated_candidates_json,
                stat_rolls_history_json, accepted_stats_json, state, rerolls_done, last_prompt,
                raw_transcript_json, verified_score_json, error_reason, created_at, updated_at, completed_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(char_key) DO UPDATE SET
                char_name = excluded.char_name,
                profile_id = excluded.profile_id,
                sex = excluded.sex,
                chosen_class = excluded.chosen_class,
                chosen_race = excluded.chosen_race,
                chosen_alignment = excluded.chosen_alignment,
                optimization_reasoning = excluded.optimization_reasoning,
                evaluated_candidates_json = excluded.evaluated_candidates_json,
                stat_rolls_history_json = excluded.stat_rolls_history_json,
                accepted_stats_json = excluded.accepted_stats_json,
                state = excluded.state,
                rerolls_done = excluded.rerolls_done,
                last_prompt = excluded.last_prompt,
                raw_transcript_json = excluded.raw_transcript_json,
                verified_score_json = excluded.verified_score_json,
                error_reason = excluded.error_reason,
                updated_at = excluded.updated_at,
                completed_at = COALESCE(excluded.completed_at, research_character_creations.completed_at)
            """,
            (
                eff_id, ck, str(char_name).strip(), eff_pid, str(sex or "M"),
                str(chosen_class), str(chosen_race), str(chosen_alignment or "Neutral"),
                str(eff_reason), json.dumps(eff_cands), json.dumps(eff_rolls), json.dumps(eff_acc),
                state, eff_rerolls, eff_prompt, json.dumps(eff_tx), json.dumps(eff_ver),
                eff_err, created_at, now, done_ts,
            ),
        )
        self.conn.commit()
        return self.get_character_creation(ck) or {}

    def _hydrate_creation(self, row: Any) -> dict[str, Any]:
        d = dict(row)
        for src_k, dst_k, default in (
            ("evaluated_candidates_json", "evaluated_candidates", []),
            ("stat_rolls_history_json", "stat_rolls_history", []),
            ("accepted_stats_json", "accepted_stats", {}),
            ("raw_transcript_json", "raw_transcript", []),
            ("verified_score_json", "verified_score", {}),
        ):
            d[dst_k] = self._decode_json_field(d.get(src_k), default)
        return d

    def get_character_creation(self, char_name_or_key: str) -> Optional[dict[str, Any]]:
        key = str(char_name_or_key or "").strip().lower()
        if not key:
            return None
        row = self.conn.execute(
            "SELECT * FROM research_character_creations WHERE char_key = ? OR creation_id = ?",
            (key, char_name_or_key),
        ).fetchone()
        return self._hydrate_creation(row) if row else None

    def list_character_creations(self, *, state: Optional[str] = None, limit: int = 50) -> list[dict[str, Any]]:
        if state is not None:
            rows = self.conn.execute(
                "SELECT * FROM research_character_creations WHERE state = ? ORDER BY updated_at DESC LIMIT ?",
                (str(state), max(1, int(limit))),
            ).fetchall()
        else:
            rows = self.conn.execute(
                "SELECT * FROM research_character_creations ORDER BY updated_at DESC LIMIT ?",
                (max(1, int(limit)),),
            ).fetchall()
        return [self._hydrate_creation(r) for r in rows]

    def get_latest_completed_creation(self) -> Optional[dict[str, Any]]:
        row = self.conn.execute(
            "SELECT * FROM research_character_creations WHERE state = 'completed' ORDER BY completed_at DESC, updated_at DESC LIMIT 1"
        ).fetchone()
        return self._hydrate_creation(row) if row else None


    # ------------------------------------------------------------------
    # Raw Telnet capture, replay & simulation verification ledger
    # ------------------------------------------------------------------
    def create_telnet_capture_session(
        self,
        capture_id: str,
        *,
        label: str,
        source: str = "live_stream",
        provenance: str = "captured_raw",
        seed: Optional[int] = None,
        timing_mode: str = "realtime",
        initial_state: Optional[dict[str, Any]] = None,
        initial_room: Optional[dict[str, Any]] = None,
        metadata: Optional[dict[str, Any]] = None,
    ) -> None:
        now_iso = utc_now_iso()
        self.conn.execute(
            """
            INSERT INTO telnet_capture_sessions (
                capture_id, label, source, provenance, seed, timing_mode,
                initial_state_json, initial_room_json, metadata_json,
                event_count, started_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?)
            ON CONFLICT(capture_id) DO UPDATE SET
                label = excluded.label,
                source = excluded.source,
                provenance = excluded.provenance,
                seed = excluded.seed,
                timing_mode = excluded.timing_mode,
                initial_state_json = excluded.initial_state_json,
                initial_room_json = excluded.initial_room_json,
                metadata_json = excluded.metadata_json,
                updated_at = excluded.updated_at
            """,
            (
                str(capture_id),
                str(label),
                str(source),
                str(provenance),
                int(seed) if seed is not None else None,
                str(timing_mode),
                json.dumps(initial_state or {}),
                json.dumps(initial_room or {}),
                json.dumps(metadata or {}),
                now_iso,
                now_iso,
            ),
        )
        self.conn.commit()

    def append_telnet_capture_event(
        self,
        capture_id: str,
        *,
        seq: int,
        rel_ts_sec: float,
        direction: str = "inbound",
        raw_ansi: str = "",
        plain_text: str = "",
        raw_b64: Optional[str] = None,
        is_prompt_hint: bool = False,
        parsed_kind: Optional[str] = None,
        pre_state: Optional[dict[str, Any]] = None,
        post_state: Optional[dict[str, Any]] = None,
        pre_room: Optional[dict[str, Any]] = None,
        post_room: Optional[dict[str, Any]] = None,
        commit: bool = True,
    ) -> None:
        now_iso = utc_now_iso()
        self.conn.execute(
            """
            INSERT INTO telnet_capture_events (
                capture_id, seq, rel_ts_sec, wall_ts_utc, direction,
                raw_ansi, plain_text, raw_b64, is_prompt_hint, parsed_kind,
                pre_state_json, post_state_json, pre_room_json, post_room_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                str(capture_id),
                int(seq),
                float(rel_ts_sec),
                now_iso,
                str(direction),
                str(raw_ansi),
                str(plain_text),
                raw_b64,
                1 if is_prompt_hint else 0,
                parsed_kind,
                json.dumps(pre_state) if pre_state is not None else None,
                json.dumps(post_state) if post_state is not None else None,
                json.dumps(pre_room) if pre_room is not None else None,
                json.dumps(post_room) if post_room is not None else None,
            ),
        )
        self.conn.execute(
            """
            UPDATE telnet_capture_sessions
            SET event_count = event_count + 1, updated_at = ?
            WHERE capture_id = ?
            """,
            (now_iso, str(capture_id)),
        )
        if commit:
            self.conn.commit()

    def finalize_telnet_capture_session(
        self,
        capture_id: str,
        *,
        metadata_updates: Optional[dict[str, Any]] = None,
    ) -> None:
        now_iso = utc_now_iso()
        sess = self.get_telnet_capture_session(capture_id)
        meta = dict((sess or {}).get("metadata") or {})
        if metadata_updates:
            meta.update(metadata_updates)
        self.conn.execute(
            """
            UPDATE telnet_capture_sessions
            SET ended_at = ?, metadata_json = ?, updated_at = ?
            WHERE capture_id = ?
            """,
            (now_iso, json.dumps(meta), now_iso, str(capture_id)),
        )
        self.conn.commit()

    def get_telnet_capture_session(self, capture_id: str) -> Optional[dict[str, Any]]:
        row = self.conn.execute(
            "SELECT * FROM telnet_capture_sessions WHERE capture_id = ? LIMIT 1",
            (str(capture_id),),
        ).fetchone()
        if not row:
            return None
        d = dict(row)
        d["initial_state"] = self._json_load_obj(d.get("initial_state_json"), {})
        d["initial_room"] = self._json_load_obj(d.get("initial_room_json"), {})
        d["metadata"] = self._json_load_obj(d.get("metadata_json"), {})
        return d

    def get_telnet_capture_events(self, capture_id: str) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM telnet_capture_events WHERE capture_id = ? ORDER BY seq ASC",
            (str(capture_id),),
        ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            d["pre_state"] = self._json_load_obj(d.get("pre_state_json"), None)
            d["post_state"] = self._json_load_obj(d.get("post_state_json"), None)
            d["pre_room"] = self._json_load_obj(d.get("pre_room_json"), None)
            d["post_room"] = self._json_load_obj(d.get("post_room_json"), None)
            out.append(d)
        return out

    def list_telnet_capture_sessions(self, limit: int = 50) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM telnet_capture_sessions ORDER BY started_at DESC LIMIT ?",
            (int(limit),),
        ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            d["initial_state"] = self._json_load_obj(d.get("initial_state_json"), {})
            d["initial_room"] = self._json_load_obj(d.get("initial_room_json"), {})
            d["metadata"] = self._json_load_obj(d.get("metadata_json"), {})
            out.append(d)
        return out

    def start_sim_verification_run(
        self,
        sim_run_id: str,
        *,
        mode: str,
        scenario_name: str,
        capture_id: Optional[str] = None,
        seed: Optional[int] = None,
        provenance: str = "simulated",
        expected: Optional[dict[str, Any]] = None,
    ) -> None:
        if provenance in ("live_mud", "empirical"):
            raise ValueError("Simulation runs cannot use live_mud or empirical provenance")
        now_iso = utc_now_iso()
        self.conn.execute(
            """
            INSERT INTO sim_verification_runs (
                sim_run_id, mode, scenario_name, capture_id, seed, provenance,
                status, expected_json, started_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, 'RUNNING', ?, ?, ?)
            """,
            (
                str(sim_run_id),
                str(mode),
                str(scenario_name),
                capture_id,
                int(seed) if seed is not None else None,
                str(provenance),
                json.dumps(expected or {}),
                now_iso,
                now_iso,
            ),
        )
        self.conn.commit()

    def append_sim_verification_step(
        self,
        sim_run_id: str,
        *,
        seq: int,
        sim_ts_sec: float = 0.0,
        input_line: Optional[str] = None,
        parsed_events: Optional[list[dict[str, Any]]] = None,
        decision_task: Optional[str] = None,
        decision_reason: Optional[str] = None,
        attempted_cmd: Optional[str] = None,
        gate_outcome: Optional[str] = None,
        sim_response: Optional[list[str]] = None,
        pre_state: Optional[dict[str, Any]] = None,
        post_state: Optional[dict[str, Any]] = None,
        anomalies: Optional[list[dict[str, Any]]] = None,
        commit: bool = True,
    ) -> None:
        self.conn.execute(
            """
            INSERT INTO sim_verification_steps (
                sim_run_id, seq, sim_ts_sec, input_line, parsed_events_json,
                decision_task, decision_reason, attempted_cmd, gate_outcome,
                sim_response_json, pre_state_json, post_state_json, anomalies_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                str(sim_run_id),
                int(seq),
                float(sim_ts_sec),
                input_line,
                json.dumps(parsed_events or []),
                decision_task,
                decision_reason,
                attempted_cmd,
                gate_outcome,
                json.dumps(sim_response or []),
                json.dumps(pre_state or {}),
                json.dumps(post_state or {}),
                json.dumps(anomalies or []),
            ),
        )
        if commit:
            self.conn.commit()

    def finish_sim_verification_run(
        self,
        sim_run_id: str,
        *,
        status: str,
        steps_executed: int,
        commands_issued: int,
        checks_passed: int,
        checks_failed: int,
        actual: Optional[dict[str, Any]] = None,
        defects: Optional[list[dict[str, Any]]] = None,
    ) -> None:
        now_iso = utc_now_iso()
        self.conn.execute(
            """
            UPDATE sim_verification_runs
            SET status = ?, steps_executed = ?, commands_issued = ?,
                checks_passed = ?, checks_failed = ?, actual_json = ?,
                defects_json = ?, ended_at = ?, updated_at = ?
            WHERE sim_run_id = ?
            """,
            (
                str(status),
                int(steps_executed),
                int(commands_issued),
                int(checks_passed),
                int(checks_failed),
                json.dumps(actual or {}),
                json.dumps(defects or []),
                now_iso,
                now_iso,
                str(sim_run_id),
            ),
        )
        self.conn.commit()

    def get_sim_verification_run(self, sim_run_id: str) -> Optional[dict[str, Any]]:
        row = self.conn.execute(
            "SELECT * FROM sim_verification_runs WHERE sim_run_id = ? LIMIT 1",
            (str(sim_run_id),),
        ).fetchone()
        if not row:
            return None
        d = dict(row)
        d["expected"] = self._json_load_obj(d.get("expected_json"), {})
        d["actual"] = self._json_load_obj(d.get("actual_json"), {})
        d["defects"] = self._json_load_obj(d.get("defects_json"), [])
        return d

    def get_sim_verification_steps(self, sim_run_id: str) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM sim_verification_steps WHERE sim_run_id = ? ORDER BY seq ASC",
            (str(sim_run_id),),
        ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            d["parsed_events"] = self._json_load_obj(d.get("parsed_events_json"), [])
            d["sim_response"] = self._json_load_obj(d.get("sim_response_json"), [])
            d["pre_state"] = self._json_load_obj(d.get("pre_state_json"), {})
            d["post_state"] = self._json_load_obj(d.get("post_state_json"), {})
            d["anomalies"] = self._json_load_obj(d.get("anomalies_json"), [])
            out.append(d)
        return out

    def list_sim_verification_runs(self, limit: int = 50) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM sim_verification_runs ORDER BY started_at DESC LIMIT ?",
            (int(limit),),
        ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            d["expected"] = self._json_load_obj(d.get("expected_json"), {})
            d["actual"] = self._json_load_obj(d.get("actual_json"), {})
            d["defects"] = self._json_load_obj(d.get("defects_json"), [])
            out.append(d)
        return out


    def get_unexplored_exits_from(
        self,
        from_room_key: str,
        *,
        now_utc: Optional[float] = None,
        include_reprobable: bool = False,
    ) -> list[dict[str, Any]]:
        if not include_reprobable:
            rows = self.conn.execute(
                """
                SELECT * FROM room_exits
                WHERE from_room_key = ?
                  AND verified = 0
                  AND blocked_reason IS NULL
                  AND is_locked = 0
                ORDER BY id ASC
                """,
                (from_room_key,),
            ).fetchall()
            return [dict(r) for r in rows]

        rows = self.conn.execute(
            """
            SELECT * FROM room_exits
            WHERE from_room_key = ?
              AND verified = 0
              AND COALESCE(is_permanent, 0) = 0
            ORDER BY id ASC
            """,
            (from_room_key,),
        ).fetchall()
        eff_now = float(now_utc) if now_utc is not None else self._now_utc()
        ctx: Optional[dict[str, Any]] = None
        out: list[dict[str, Any]] = []
        for row in rows:
            d = dict(row)
            if not d.get("blocked_reason") and not d.get("is_locked") and not d.get("failure_category"):
                out.append(d)
                continue
            if ctx is None:
                ctx = self.get_exit_evaluation_context()
            rep = self.evaluate_exit_reprobe(d, context=ctx, now_utc=eff_now)
            if rep["should_reprobe"]:
                d["reprobe_trigger"] = rep.get("trigger")
                out.append(d)
        return out

    def find_rooms_with_unexplored_exits(
        self,
        *,
        now_utc: Optional[float] = None,
        include_reprobable: bool = False,
    ) -> list[str]:
        if not include_reprobable:
            rows = self.conn.execute(
                """
                SELECT DISTINCT e.from_room_key
                FROM room_exits e
                JOIN rooms r ON r.room_key = e.from_room_key
                WHERE e.verified = 0
                  AND e.blocked_reason IS NULL
                  AND e.is_locked = 0
                  AND r.dangerous = 0
                """
            ).fetchall()
            return [r["from_room_key"] for r in rows]

        rows = self.conn.execute(
            """
            SELECT e.*
            FROM room_exits e
            JOIN rooms r ON r.room_key = e.from_room_key
            WHERE e.verified = 0
              AND COALESCE(e.is_permanent, 0) = 0
              AND r.dangerous = 0
            ORDER BY e.id ASC
            """
        ).fetchall()
        eff_now = float(now_utc) if now_utc is not None else self._now_utc()
        ctx: Optional[dict[str, Any]] = None
        seen_rooms: list[str] = []
        seen_set: set[str] = set()
        for row in rows:
            fk = str(row["from_room_key"])
            if fk in seen_set:
                continue
            d = dict(row)
            if not d.get("blocked_reason") and not d.get("is_locked") and not d.get("failure_category"):
                seen_rooms.append(fk)
                seen_set.add(fk)
                continue
            if ctx is None:
                ctx = self.get_exit_evaluation_context()
            if self.evaluate_exit_reprobe(d, context=ctx, now_utc=eff_now)["should_reprobe"]:
                seen_rooms.append(fk)
                seen_set.add(fk)
        return seen_rooms

    def record_secret_discovery(
        self,
        room_key: str,
        keyword_matched: str,
        command_used: str,
        result_plain: str,
        discovered_exit_dir: Optional[str] = None,
    ) -> None:
        self.conn.execute(
            """
            INSERT INTO secret_discoveries (
                room_key, keyword_matched, command_used, result_plain, discovered_exit_dir, discovered_at
            ) VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(room_key, keyword_matched, command_used) DO UPDATE SET
                result_plain = excluded.result_plain,
                discovered_exit_dir = COALESCE(excluded.discovered_exit_dir, secret_discoveries.discovered_exit_dir),
                discovered_at = excluded.discovered_at
            """,
            (room_key, keyword_matched, command_used, result_plain, discovered_exit_dir, utc_now_iso()),
        )
        self.conn.commit()

    def upsert_help_topic(
        self,
        primary_keyword: str,
        min_level: int,
        aliases: list[str],
        keywords_raw: str,
        body_raw_ansi: Optional[str] = None,
        body_plain: Optional[str] = None,
        hlist_level_seen: Optional[int] = None,
    ) -> None:
        now = utc_now_iso() if body_plain is not None else None
        self.conn.execute(
            """
            INSERT INTO help_topics (
                primary_keyword, min_level, aliases_json, keywords_raw,
                body_raw_ansi, body_plain, hlist_level_seen, captured_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(primary_keyword) DO UPDATE SET
                min_level = MIN(help_topics.min_level, excluded.min_level),
                aliases_json = excluded.aliases_json,
                keywords_raw = excluded.keywords_raw,
                body_raw_ansi = COALESCE(excluded.body_raw_ansi, help_topics.body_raw_ansi),
                body_plain = COALESCE(excluded.body_plain, help_topics.body_plain),
                hlist_level_seen = COALESCE(excluded.hlist_level_seen, help_topics.hlist_level_seen),
                captured_at = COALESCE(excluded.captured_at, help_topics.captured_at)
            """,
            (
                primary_keyword,
                min_level,
                json.dumps(aliases),
                keywords_raw,
                body_raw_ansi,
                body_plain,
                hlist_level_seen,
                now,
            ),
        )
        self.conn.commit()

    def get_help_topics_missing_body(self) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            """
            SELECT primary_keyword, min_level, aliases_json
            FROM help_topics
            WHERE body_plain IS NULL
            ORDER BY min_level ASC, primary_keyword ASC
            """
        ).fetchall()
        return [dict(r) for r in rows]

    def get_help_topic_body(self, keyword: str) -> Optional[str]:
        row = self.conn.execute(
            "SELECT body_plain FROM help_topics WHERE LOWER(primary_keyword) = LOWER(?)",
            (keyword,),
        ).fetchone()
        return row["body_plain"] if row else None

    def has_help_topic(self, keyword: str) -> bool:
        row = self.conn.execute(
            "SELECT 1 FROM help_topics WHERE LOWER(primary_keyword) = LOWER(?)",
            (keyword,),
        ).fetchone()
        return row is not None

    def has_help_topic_body(self, primary_keyword: str) -> bool:
        row = self.conn.execute(
            "SELECT 1 FROM help_topics WHERE primary_keyword = ? AND body_plain IS NOT NULL",
            (primary_keyword,),
        ).fetchone()
        return row is not None

    def upsert_skill(
        self,
        class_name: str,
        entry_type: str,
        level: int,
        name: str,
        adept_pct: int,
        *,
        min_pos: Optional[str] = None,
        required_style: Optional[str] = None,
    ) -> None:
        clean_pos = str(min_pos).strip() if min_pos else None
        clean_style = str(required_style).strip() if required_style else None
        self.conn.execute(
            """
            INSERT INTO skills (class, type, level, name, adept_pct, min_pos, required_style, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(class, type, name) DO UPDATE SET
                level = excluded.level,
                adept_pct = excluded.adept_pct,
                min_pos = COALESCE(excluded.min_pos, skills.min_pos),
                required_style = COALESCE(excluded.required_style, skills.required_style),
                updated_at = excluded.updated_at
            """,
            (class_name, entry_type, level, name, adept_pct, clean_pos, clean_style, utc_now_iso()),
        )
        self.conn.commit()

    def character_has_skill(self, class_name: Optional[str], skill_name: str) -> bool:
        parts = split_class_names(class_name)
        if not parts:
            return False
        phs = ",".join("LOWER(?)" for _ in parts)
        row = self.conn.execute(
            f"""
            SELECT 1 FROM skills
            WHERE LOWER(class) IN ({phs}) AND LOWER(name) = LOWER(?)
            """,
            (*parts, skill_name),
        ).fetchone()
        return row is not None

    def character_has_unlocked_skill(
        self, class_name: Optional[str], skill_name: str, level: Optional[int]
    ) -> bool:
        parts = split_class_names(class_name)
        if not parts:
            return False
        eff_lvl = int(level) if level is not None else 1
        phs = ",".join("LOWER(?)" for _ in parts)
        row = self.conn.execute(
            f"""
            SELECT 1 FROM skills
            WHERE LOWER(class) IN ({phs}) AND LOWER(name) = LOWER(?) AND level <= ?
            """,
            (*parts, skill_name, eff_lvl),
        ).fetchone()
        return row is not None

    def get_character_skill_record(
        self,
        char_name: Optional[str],
        class_name: Optional[str],
        skill_name: str,
    ) -> Optional[dict[str, Any]]:
        parts = split_class_names(class_name)
        if not parts or not skill_name:
            return None
        sk_low = skill_name.strip().lower()
        phs = ",".join("LOWER(?)" for _ in parts)
        cname = str(char_name or "").strip()
        if not cname:
            st = self.get_character_state()
            cname = str(st.get("char_name") or "Player").strip() or "Player"
        row = self.conn.execute(
            f"""
            SELECT * FROM character_skills
            WHERE LOWER(char_name) = LOWER(?)
              AND LOWER(class_name) IN ({phs})
              AND LOWER(skill_name) = LOWER(?)
            ORDER BY practice_verified DESC, current_pct DESC, updated_at DESC
            LIMIT 1
            """,
            (cname, *parts, sk_low),
        ).fetchone()
        if row is not None:
            return dict(row)
        # Fallback if char_name was not yet known when character_skills was seeded (e.g. 'Player')
        if char_name is None and cname.lower() == "player":
            row2 = self.conn.execute(
                f"""
                SELECT * FROM character_skills
                WHERE LOWER(class_name) IN ({phs})
                  AND LOWER(skill_name) = LOWER(?)
                ORDER BY practice_verified DESC, current_pct DESC, updated_at DESC
                LIMIT 1
                """,
                (*parts, sk_low),
            ).fetchone()
            return dict(row2) if row2 is not None else None
        return None

    def get_character_skill_pct(
        self,
        char_name: Optional[str],
        class_name: Optional[str],
        skill_name: str,
    ) -> int:
        rec = self.get_character_skill_record(char_name, class_name, skill_name)
        return int(rec.get("current_pct") or 0) if rec else 0

    _POSITION_RANKS: dict[str, int] = {
        "dead": 0,
        "mortal": 1,
        "mortally": 1,
        "incap": 2,
        "incapacitated": 2,
        "stunned": 3,
        "sleeping": 4,
        "sleep": 4,
        "resting": 5,
        "rest": 5,
        "sitting": 6,
        "sit": 6,
        "fighting": 7,
        "berserk": 7,
        "aggressive": 7,
        "defensive": 7,
        "evasive": 7,
        "standing": 8,
        "stand": 8,
    }
    _STYLE_CALM_ORDER: dict[str, int] = {
        "evasive": 0,
        "defensive": 1,
        "standard": 2,
        "aggressive": 3,
        "berserk": 4,
    }

    @classmethod
    def is_position_compatible(
        cls,
        current_position: Optional[str],
        min_pos: Optional[str],
        *,
        in_combat: bool = False,
    ) -> bool:
        req = str(min_pos or "").strip().lower()
        if not req:
            return True
        req_rank = cls._POSITION_RANKS.get(req)
        if req_rank is None:
            return True
        cur = str(current_position or "").strip().lower()
        if in_combat:
            cur_rank = cls._POSITION_RANKS.get(cur, 7)
            if cur_rank > 7:
                cur_rank = 7
        elif not cur:
            return True
        else:
            cur_rank = cls._POSITION_RANKS.get(cur, 8)
        return cur_rank >= req_rank

    @classmethod
    def is_style_compatible(
        cls,
        current_style: Optional[str],
        required_style: Optional[str],
    ) -> bool:
        req = str(required_style or "").strip().lower()
        cur = str(current_style or "").strip().lower()
        if not req or not cur:
            return True
        req_ord = cls._STYLE_CALM_ORDER.get(req)
        cur_ord = cls._STYLE_CALM_ORDER.get(cur)
        if req_ord is None or cur_ord is None:
            return cur == req
        return cur_ord <= req_ord

    def evaluate_skill_usability(
        self,
        class_name: Optional[str],
        skill_name: str,
        level: Optional[int] = None,
        *,
        char_name: Optional[str] = None,
        position: Optional[str] = None,
        combat_style: Optional[str] = None,
        in_combat: Optional[bool] = None,
        enforce_position_style: bool = True,
    ) -> dict[str, Any]:
        """Distinguish class unlock level, practice percentage, MinPos/style, and runtime usability."""
        st = self.get_character_state()
        cls = (class_name or st.get("class_name") or "").strip()
        if not cls or not skill_name or not skill_name.strip():
            return {
                "usable": False,
                "unlocked": False,
                "reason": "missing_class",
                "skill_level": None,
                "current_pct": 0,
                "adept_pct": None,
                "min_pos": None,
                "required_style": None,
                "position_compatible": True,
                "style_compatible": True,
                "practice_verified": False,
                "trainer_capped": False,
                "practice_failed_reason": None,
                "deferred_until_utc": None,
            }
        eff_lvl = int(level) if level is not None else int(st.get("level") or 1)
        cname = str(char_name or st.get("char_name") or "Player").strip() or "Player"
        sk_clean = skill_name.strip().lower()

        cls_parts = split_class_names(cls) or [cls]
        phs = ",".join("LOWER(?)" for _ in cls_parts)
        slist_row = self.conn.execute(
            f"""
            SELECT * FROM skills
            WHERE LOWER(class) IN ({phs}) AND LOWER(name) = LOWER(?)
            ORDER BY level ASC
            LIMIT 1
            """,
            (*cls_parts, sk_clean),
        ).fetchone()
        cs_row = self.get_character_skill_record(cname, cls, sk_clean)

        cur_pct = int(cs_row.get("current_pct") or 0) if cs_row else 0
        prac_verified = bool(cs_row.get("practice_verified")) if cs_row else False
        trainer_capped = bool(cs_row.get("trainer_capped")) if cs_row else False
        failed_reason = cs_row.get("practice_failed_reason") if cs_row else None
        deferred_until = cs_row.get("deferred_until_utc") if cs_row else None
        # The class SLIST row is authoritative for MinPos/fighting style.
        # A per-character practice row may omit these fields; never let that
        # omission silently make a position-restricted ability usable.
        min_pos = (
            (slist_row["min_pos"] if slist_row else None)
            or (cs_row.get("min_pos") if cs_row else None)
        )
        req_style = (
            (slist_row["required_style"] if slist_row else None)
            or (cs_row.get("required_style") if cs_row else None)
        )
        eff_pos = position if position is not None else st.get("position")
        eff_style = combat_style if combat_style is not None else st.get("combat_style")
        eff_combat = bool(in_combat) if in_combat is not None else bool(st.get("in_combat"))
        pos_ok = self.is_position_compatible(eff_pos, min_pos, in_combat=eff_combat)
        style_ok = self.is_style_compatible(eff_style, req_style)

        if slist_row is not None:
            sk_lvl = int(slist_row["level"])
            adept_pct = int(slist_row["adept_pct"])
            if sk_lvl > eff_lvl:
                return {
                    "usable": False,
                    "unlocked": False,
                    "reason": "below_unlock_level",
                    "skill_level": sk_lvl,
                    "current_pct": cur_pct,
                    "adept_pct": adept_pct,
                    "min_pos": min_pos,
                    "required_style": req_style,
                    "position_compatible": pos_ok,
                    "style_compatible": style_ok,
                    "practice_verified": prac_verified,
                    "trainer_capped": trainer_capped,
                    "practice_failed_reason": failed_reason,
                    "deferred_until_utc": deferred_until,
                }
        else:
            if cs_row is None:
                return {
                    "usable": False,
                    "unlocked": False,
                    "reason": "not_in_class_skills",
                    "skill_level": None,
                    "current_pct": 0,
                    "adept_pct": None,
                    "min_pos": None,
                    "required_style": None,
                    "position_compatible": True,
                    "style_compatible": True,
                    "practice_verified": False,
                    "trainer_capped": False,
                    "practice_failed_reason": None,
                    "deferred_until_utc": None,
                }
            sk_lvl = int(cs_row.get("unlocked_level") or 1)
            adept_pct = int(cs_row.get("adept_pct") or 100)
            if sk_lvl > eff_lvl:
                return {
                    "usable": False,
                    "unlocked": False,
                    "reason": "below_unlock_level",
                    "skill_level": sk_lvl,
                    "current_pct": cur_pct,
                    "adept_pct": adept_pct,
                    "min_pos": min_pos,
                    "required_style": req_style,
                    "position_compatible": pos_ok,
                    "style_compatible": style_ok,
                    "practice_verified": prac_verified,
                    "trainer_capped": trainer_capped,
                    "practice_failed_reason": failed_reason,
                    "deferred_until_utc": deferred_until,
                }

        if cs_row is None:
            return {
                "usable": False,
                "unlocked": True,
                "reason": "unpractised_unrecorded",
                "skill_level": sk_lvl,
                "current_pct": 0,
                "adept_pct": adept_pct,
                "min_pos": min_pos,
                "required_style": req_style,
                "position_compatible": pos_ok,
                "style_compatible": style_ok,
                "practice_verified": False,
                "trainer_capped": False,
                "practice_failed_reason": None,
                "deferred_until_utc": None,
            }
        if cur_pct <= 0:
            return {
                "usable": False,
                "unlocked": True,
                "reason": "unpractised_0_pct",
                "skill_level": sk_lvl,
                "current_pct": 0,
                "adept_pct": adept_pct,
                "min_pos": min_pos,
                "required_style": req_style,
                "position_compatible": pos_ok,
                "style_compatible": style_ok,
                "practice_verified": prac_verified,
                "trainer_capped": trainer_capped,
                "practice_failed_reason": failed_reason,
                "deferred_until_utc": deferred_until,
            }
        if enforce_position_style and not pos_ok:
            return {
                "usable": False,
                "unlocked": True,
                "reason": "incompatible_position",
                "skill_level": sk_lvl,
                "current_pct": cur_pct,
                "adept_pct": adept_pct,
                "min_pos": min_pos,
                "required_style": req_style,
                "position_compatible": False,
                "style_compatible": style_ok,
                "practice_verified": prac_verified,
                "trainer_capped": trainer_capped,
                "practice_failed_reason": failed_reason,
                "deferred_until_utc": deferred_until,
            }
        if enforce_position_style and not style_ok:
            return {
                "usable": False,
                "unlocked": True,
                "reason": "incompatible_style",
                "skill_level": sk_lvl,
                "current_pct": cur_pct,
                "adept_pct": adept_pct,
                "min_pos": min_pos,
                "required_style": req_style,
                "position_compatible": pos_ok,
                "style_compatible": False,
                "practice_verified": prac_verified,
                "trainer_capped": trainer_capped,
                "practice_failed_reason": failed_reason,
                "deferred_until_utc": deferred_until,
            }
        return {
            "usable": True,
            "unlocked": True,
            "reason": "usable",
            "skill_level": sk_lvl,
            "current_pct": cur_pct,
            "adept_pct": adept_pct,
            "min_pos": min_pos,
            "required_style": req_style,
            "position_compatible": pos_ok,
            "style_compatible": style_ok,
            "practice_verified": prac_verified,
            "trainer_capped": trainer_capped,
            "practice_failed_reason": failed_reason,
            "deferred_until_utc": deferred_until,
        }

    def character_has_usable_skill(
        self,
        class_name: Optional[str],
        skill_name: str,
        level: Optional[int] = None,
        *,
        char_name: Optional[str] = None,
    ) -> bool:
        """True ONLY when ability is unlocked by level AND actually practised (> 0%) in character_skills."""
        return bool(
            self.evaluate_skill_usability(
                class_name,
                skill_name,
                level,
                char_name=char_name,
            )["usable"]
        )

    def ensure_class_crawl_entry(self, class_name: str, class_index: Optional[int] = None) -> None:
        self.conn.execute(
            """
            INSERT INTO class_crawl_status (class_name, class_index, status, updated_at)
            VALUES (?, ?, 'pending', ?)
            ON CONFLICT(class_name) DO UPDATE SET
                class_index = COALESCE(excluded.class_index, class_crawl_status.class_index)
            """,
            (class_name, class_index, utc_now_iso()),
        )
        self.conn.commit()

    def set_class_crawl_status(
        self,
        class_name: str,
        status: str,
        refusal_message: Optional[str] = None,
        last_character_class: Optional[str] = None,
    ) -> None:
        self.conn.execute(
            """
            INSERT INTO class_crawl_status (
                class_name, status, refusal_message, attempts, last_character_class, updated_at
            ) VALUES (?, ?, ?, 1, ?, ?)
            ON CONFLICT(class_name) DO UPDATE SET
                status = excluded.status,
                refusal_message = excluded.refusal_message,
                attempts = class_crawl_status.attempts + 1,
                last_character_class = excluded.last_character_class,
                updated_at = excluded.updated_at
            """,
            (class_name, status, refusal_message, last_character_class, utc_now_iso()),
        )
        self.conn.commit()

    def get_classes_to_crawl(
        self,
        current_char_class: Optional[str],
        *,
        max_attempts: int = 2,
        own_class_only: bool = False,
    ) -> list[dict[str, Any]]:
        if own_class_only:
            cls_clean = str(current_char_class or "").strip()
            if not cls_clean:
                return []
            rows = self.conn.execute(
                """
                SELECT * FROM class_crawl_status
                WHERE LOWER(class_name) = LOWER(?)
                  AND status IN ('pending', 'refused_wrong_class', 'no_entries', 'error')
                  AND COALESCE(attempts, 0) < ?
                ORDER BY COALESCE(class_index, 999) ASC, class_name ASC
                """,
                (cls_clean, int(max_attempts)),
            ).fetchall()
            return [dict(r) for r in rows]
        rows = self.conn.execute(
            """
            SELECT * FROM class_crawl_status
            WHERE (
                status = 'pending'
                OR (
                    status IN ('refused_wrong_class', 'no_entries', 'error')
                    AND LOWER(class_name) = LOWER(COALESCE(?, ''))
                )
            )
              AND COALESCE(attempts, 0) < ?
            ORDER BY COALESCE(class_index, 999) ASC, class_name ASC
            """,
            (current_char_class, int(max_attempts)),
        ).fetchall()
        return [dict(r) for r in rows]

    def get_crawl_coverage(self, crawl_name: str) -> dict[str, Any]:
        row = self.conn.execute(
            "SELECT * FROM crawl_coverage WHERE crawl_name = ?", (crawl_name,)
        ).fetchone()
        if row:
            return dict(row)
        return {"crawl_name": crawl_name, "max_level_covered": -1, "status": "pending"}

    def set_crawl_coverage(
        self,
        crawl_name: str,
        status: str,
        max_level_covered: Optional[int] = None,
        notes: Optional[str] = None,
    ) -> None:
        now = utc_now_iso()
        prev = self.get_crawl_coverage(crawl_name)
        lvl = max_level_covered if max_level_covered is not None else prev.get("max_level_covered", -1)
        self.conn.execute(
            """
            INSERT INTO crawl_coverage (crawl_name, max_level_covered, status, last_run_at, notes)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(crawl_name) DO UPDATE SET
                max_level_covered = MAX(crawl_coverage.max_level_covered, excluded.max_level_covered),
                status = excluded.status,
                last_run_at = excluded.last_run_at,
                notes = COALESCE(excluded.notes, crawl_coverage.notes)
            """,
            (crawl_name, lvl, status, now, notes),
        )
        self.conn.commit()

    def save_command_capture(self, command: str, raw_ansi: str, plain_text: str) -> None:
        self.conn.execute(
            """
            INSERT INTO command_captures (command, raw_ansi, plain_text, captured_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(command) DO UPDATE SET
                raw_ansi = excluded.raw_ansi,
                plain_text = excluded.plain_text,
                captured_at = excluded.captured_at
            """,
            (command, raw_ansi, plain_text, utc_now_iso()),
        )
        self.conn.commit()

    def get_command_capture(self, command: str) -> Optional[dict[str, Any]]:
        row = self.conn.execute(
            "SELECT * FROM command_captures WHERE command = ?", (command,)
        ).fetchone()
        return dict(row) if row else None

    def has_command_capture(self, command: str) -> bool:
        row = self.conn.execute(
            "SELECT 1 FROM command_captures WHERE command = ?", (command,)
        ).fetchone()
        return row is not None

    def upsert_command_registry(
        self,
        *,
        command_name: str,
        category: Optional[str] = None,
        min_level: Optional[int] = None,
        help_keyword: Optional[str] = None,
        help_verified: Optional[bool] = None,
    ) -> None:
        cmd = command_name.strip().lower()
        if not cmd:
            return
        now = utc_now_iso()
        hk = (help_keyword or cmd).strip().upper()
        hv = (1 if help_verified else 0) if help_verified is not None else None
        self.conn.execute(
            """
            INSERT INTO command_registry (
                command_name, category, min_level, help_keyword, help_verified, first_seen, last_seen
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(command_name) DO UPDATE SET
                category = COALESCE(excluded.category, command_registry.category),
                min_level = COALESCE(excluded.min_level, command_registry.min_level),
                help_keyword = COALESCE(excluded.help_keyword, command_registry.help_keyword),
                help_verified = COALESCE(?, command_registry.help_verified),
                last_seen = excluded.last_seen
            """,
            (
                cmd,
                category,
                int(min_level) if min_level is not None else None,
                hk,
                hv if hv is not None else 0,
                now,
                now,
                hv,
            ),
        )
        self.conn.commit()

    def get_command_registry(self, *, unverified_only: bool = False) -> list[dict[str, Any]]:
        where = " WHERE help_verified = 0" if unverified_only else ""
        rows = self.conn.execute(
            f"SELECT * FROM command_registry{where} ORDER BY COALESCE(min_level, 0) ASC, command_name ASC"
        ).fetchall()
        return [dict(r) for r in rows]

    def get_command_registry_entry(self, command_name: str) -> Optional[dict[str, Any]]:
        cmd = (command_name or "").strip().lower()
        if not cmd:
            return None
        row = self.conn.execute(
            "SELECT * FROM command_registry WHERE LOWER(command_name) = LOWER(?) LIMIT 1",
            (cmd,),
        ).fetchone()
        return dict(row) if row else None

    def mark_command_help_verified(
        self,
        command_name: str,
        verified: bool = True,
        help_keyword: Optional[str] = None,
    ) -> None:
        cmd = command_name.strip().lower()
        if not cmd:
            return
        now = utc_now_iso()
        hk = help_keyword.strip().upper() if help_keyword else None
        self.conn.execute(
            """
            UPDATE command_registry
            SET help_verified = ?,
                help_keyword = COALESCE(?, help_keyword),
                last_seen = ?
            WHERE LOWER(command_name) = LOWER(?) OR LOWER(COALESCE(help_keyword, '')) = LOWER(?)
            """,
            (1 if verified else 0, hk, now, cmd, cmd),
        )
        self.conn.commit()

    def is_command_verified(self, command_name: str) -> bool:
        cmd = command_name.strip().lower()
        if not cmd:
            return False
        row = self.conn.execute(
            """
            SELECT 1 FROM command_registry
            WHERE LOWER(command_name) = LOWER(?) AND help_verified = 1
            LIMIT 1
            """,
            (cmd,),
        ).fetchone()
        return row is not None

    def add_help_topic_stub_if_missing(self, primary_keyword: str, min_level: int = 0) -> bool:
        kw = primary_keyword.strip().upper()
        if not kw or self.has_help_topic(kw):
            return False
        self.conn.execute(
            """
            INSERT OR IGNORE INTO help_topics (
                primary_keyword, min_level, aliases_json, keywords_raw,
                body_raw_ansi, body_plain, hlist_level_seen, captured_at
            ) VALUES (?, ?, ?, ?, NULL, NULL, NULL, NULL)
            """,
            (kw, int(min_level), json.dumps([kw]), kw),
        )
        self.conn.commit()
        return True

    def upsert_area(
        self,
        name: str,
        raw_line: str = "",
        level_range: Optional[str] = None,
        avg_mob_level: Optional[int] = None,
        rec_min_level: Optional[int] = None,
        rec_max_level: Optional[int] = None,
        author: Optional[str] = None,
    ) -> None:
        self.conn.execute(
            """
            INSERT INTO areas (
                name, raw_line, level_range, avg_mob_level, rec_min_level, rec_max_level, author, captured_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(name) DO UPDATE SET
                raw_line = excluded.raw_line,
                level_range = COALESCE(excluded.level_range, areas.level_range),
                avg_mob_level = COALESCE(excluded.avg_mob_level, areas.avg_mob_level),
                rec_min_level = COALESCE(excluded.rec_min_level, areas.rec_min_level),
                rec_max_level = COALESCE(excluded.rec_max_level, areas.rec_max_level),
                author = COALESCE(excluded.author, areas.author),
                captured_at = excluded.captured_at
            """,
            (name, raw_line, level_range, avg_mob_level, rec_min_level, rec_max_level, author, utc_now_iso()),
        )
        self.conn.commit()

    @staticmethod
    def _normalize_area_lookup(name: str) -> str:
        s = str(name or "").strip()
        s = re.sub(r"\s*\(By\s+[^)]+\)\s*[.:!\"']*$", "", s, flags=re.IGNORECASE).strip()
        s = re.sub(r"^area\s+", "", s, flags=re.IGNORECASE).strip()
        s = re.sub(r"\s*\(By\s+[^)]+\)\s*[.:!\"']*$", "", s, flags=re.IGNORECASE).strip()
        return s.strip(" .:-\"'").lower()

    def get_area(self, name: str) -> Optional[dict[str, Any]]:
        row = self.conn.execute("SELECT * FROM areas WHERE name = ?", (name,)).fetchone()
        if row:
            return dict(row)
        norm = self._normalize_area_lookup(name)
        if not norm:
            return None
        row_ci = self.conn.execute(
            "SELECT * FROM areas WHERE LOWER(name) = ? LIMIT 1",
            (norm,),
        ).fetchone()
        if row_ci:
            return dict(row_ci)
        for cand in self.conn.execute("SELECT * FROM areas").fetchall():
            if self._normalize_area_lookup(str(cand["name"])) == norm:
                return dict(cand)
        return None

    def upsert_simple_entity(self, table: str, name: str, raw_line: str) -> None:
        if table not in ("deities", "quests", "clans"):
            raise ValueError(f"Unsupported entity table: {table}")
        self.conn.execute(
            f"""
            INSERT INTO {table} (name, raw_line, captured_at)
            VALUES (?, ?, ?)
            ON CONFLICT(name) DO UPDATE SET
                raw_line = excluded.raw_line,
                captured_at = excluded.captured_at
            """,
            (name, raw_line, utc_now_iso()),
        )
        self.conn.commit()

    def upsert_quest_record(
        self,
        name: str,
        raw_line: str,
        *,
        status: Optional[str] = None,
        objective_type: Optional[str] = None,
        target_mob: Optional[str] = None,
        target_item: Optional[str] = None,
        target_area: Optional[str] = None,
        requirements: Optional[dict[str, Any]] = None,
        steps: Optional[list[dict[str, Any]]] = None,
        rewards_text: Optional[str] = None,
        min_level: Optional[int] = None,
        alignment_note: Optional[str] = None,
        fail_count: Optional[int] = None,
        last_error: Optional[str] = None,
        raw_assignment_text: Optional[str] = None,
        quest_type: Optional[str] = None,
        source_type: Optional[str] = None,
        giver_room_key: Optional[str] = None,
        needs_review: Optional[bool] = None,
        review_reason: Optional[str] = None,
        current_step_index: Optional[int] = None,
        time_remaining: Optional[int] = None,
        room_hint: Optional[str] = None,
    ) -> None:
        now = utc_now_iso()
        req_json = json.dumps(requirements if requirements is not None else {})
        steps_json = json.dumps(steps if steps is not None else [])
        st_val = status or "pending"
        nr_val = 1 if needs_review else 0
        csi_val = int(current_step_index) if current_step_index is not None else 0
        tr_val = int(time_remaining) if time_remaining is not None else None
        self.conn.execute(
            """
            INSERT INTO quests (
                name, raw_line, captured_at, status, objective_type,
                target_mob, target_item, target_area, requirements_json,
                steps_json, current_step_index, rewards_text, min_level, alignment_note,
                fail_count, last_error, updated_at,
                raw_assignment_text, quest_type, source_type, giver_room_key,
                needs_review, review_reason, time_remaining, room_hint
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(name) DO UPDATE SET
                raw_line = excluded.raw_line,
                status = CASE
                    WHEN quests.status = 'completed' AND ? IS NULL THEN quests.status
                    WHEN ? IS NOT NULL THEN ?
                    ELSE quests.status
                END,
                objective_type = COALESCE(excluded.objective_type, quests.objective_type),
                target_mob = COALESCE(excluded.target_mob, quests.target_mob),
                target_item = COALESCE(excluded.target_item, quests.target_item),
                target_area = COALESCE(excluded.target_area, quests.target_area),
                requirements_json = CASE WHEN excluded.requirements_json != '{}' THEN excluded.requirements_json ELSE quests.requirements_json END,
                steps_json = CASE WHEN excluded.steps_json != '[]' THEN excluded.steps_json ELSE quests.steps_json END,
                current_step_index = COALESCE(?, quests.current_step_index),
                rewards_text = COALESCE(excluded.rewards_text, quests.rewards_text),
                min_level = COALESCE(excluded.min_level, quests.min_level),
                alignment_note = COALESCE(excluded.alignment_note, quests.alignment_note),
                fail_count = COALESCE(?, quests.fail_count),
                last_error = COALESCE(?, quests.last_error),
                updated_at = excluded.updated_at,
                raw_assignment_text = COALESCE(excluded.raw_assignment_text, quests.raw_assignment_text),
                quest_type = COALESCE(excluded.quest_type, quests.quest_type),
                source_type = COALESCE(excluded.source_type, quests.source_type),
                giver_room_key = COALESCE(excluded.giver_room_key, quests.giver_room_key),
                needs_review = CASE WHEN ? IS NOT NULL THEN ? ELSE quests.needs_review END,
                review_reason = COALESCE(excluded.review_reason, quests.review_reason),
                time_remaining = COALESCE(excluded.time_remaining, quests.time_remaining),
                room_hint = COALESCE(excluded.room_hint, quests.room_hint)
            """,
            (
                name.strip(),
                raw_line,
                now,
                st_val,
                objective_type,
                target_mob,
                target_item,
                target_area,
                req_json,
                steps_json,
                csi_val,
                rewards_text,
                min_level,
                alignment_note,
                fail_count if fail_count is not None else 0,
                last_error,
                now,
                raw_assignment_text,
                quest_type,
                source_type or "log",
                giver_room_key,
                nr_val,
                review_reason,
                tr_val,
                room_hint,
                status,
                status,
                status,
                current_step_index,
                fail_count,
                last_error,
                needs_review,
                nr_val,
            ),
        )
        self.conn.commit()

    def get_quest(self, name: str) -> Optional[dict[str, Any]]:
        row = self.conn.execute(
            "SELECT * FROM quests WHERE LOWER(name) = LOWER(?)", (name.strip(),)
        ).fetchone()
        return dict(row) if row else None

    def get_quests(self, status: Optional[str] = None) -> list[dict[str, Any]]:
        if status is not None:
            rows = self.conn.execute(
                "SELECT * FROM quests WHERE LOWER(status) = LOWER(?) ORDER BY captured_at ASC, name ASC",
                (status,),
            ).fetchall()
        else:
            rows = self.conn.execute(
                "SELECT * FROM quests ORDER BY captured_at ASC, name ASC"
            ).fetchall()
        return [dict(r) for r in rows]

    def update_quest_status(
        self,
        name: str,
        status: str,
        *,
        rewards_text: Optional[str] = None,
        fail_count: Optional[int] = None,
        last_error: Optional[str] = None,
        steps: Optional[list[dict[str, Any]]] = None,
        requirements: Optional[dict[str, Any]] = None,
        needs_review: Optional[bool] = None,
        review_reason: Optional[str] = None,
        quest_type: Optional[str] = None,
        current_step_index: Optional[int] = None,
        target_mob: Optional[str] = None,
        target_item: Optional[str] = None,
        target_area: Optional[str] = None,
        time_remaining: Optional[int] = None,
        room_hint: Optional[str] = None,
    ) -> None:
        fields: dict[str, Any] = {"status": status, "updated_at": utc_now_iso()}
        if rewards_text is not None:
            fields["rewards_text"] = rewards_text
        if fail_count is not None:
            fields["fail_count"] = int(fail_count)
        if last_error is not None:
            fields["last_error"] = last_error
        if steps is not None:
            fields["steps_json"] = json.dumps(steps)
        if requirements is not None:
            fields["requirements_json"] = json.dumps(requirements)
        if needs_review is not None:
            fields["needs_review"] = 1 if needs_review else 0
        if review_reason is not None:
            fields["review_reason"] = review_reason
        if quest_type is not None:
            fields["quest_type"] = quest_type
        if current_step_index is not None:
            fields["current_step_index"] = int(current_step_index)
        if target_mob is not None:
            fields["target_mob"] = target_mob
        if target_item is not None:
            fields["target_item"] = target_item
        if target_area is not None:
            fields["target_area"] = target_area
        if time_remaining is not None:
            fields["time_remaining"] = int(time_remaining)
        if room_hint is not None:
            fields["room_hint"] = room_hint
        cols = ", ".join(f"{k} = ?" for k in fields)
        vals = [*fields.values(), name.strip()]
        self.conn.execute(f"UPDATE quests SET {cols} WHERE LOWER(name) = LOWER(?)", vals)
        self.conn.commit()

    def mark_quest_needs_review(self, name: str, reason: str, *, status: str = "needs_review") -> None:
        self.update_quest_status(
            name,
            status,
            last_error=reason,
            needs_review=True,
            review_reason=reason,
        )

    def get_quests_needing_review(self) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM quests WHERE needs_review = 1 ORDER BY updated_at DESC, name ASC"
        ).fetchall()
        return [dict(r) for r in rows]

    def upsert_social_header(self, social_name: str) -> None:
        self.conn.execute(
            """
            INSERT INTO socials_headers (social_name, captured_at)
            VALUES (?, ?)
            ON CONFLICT(social_name) DO UPDATE SET captured_at = excluded.captured_at
            """,
            (social_name, utc_now_iso()),
        )
        self.conn.commit()

    # Catalogue helpers (Part B)
    def upsert_mob(
        self,
        name: str,
        aggro: Optional[bool] = None,
        consider_text: Optional[str] = None,
        mob_alignment: Optional[str] = None,
        mob_level: Optional[int] = None,
        equipment_inspected: Optional[bool] = None,
    ) -> None:
        clean_name = clean_mob_presence_name(name) or str(name or "").strip()
        if not clean_name or is_non_mob_entity(clean_name) or is_non_mob_entity(name):
            return
        now = utc_now_iso()
        aggro_val = 1 if aggro else 0
        eq_val = 1 if equipment_inspected else 0
        self.conn.execute(
            """
            INSERT INTO mobs (name, aggro, consider_text, mob_alignment, mob_level, equipment_inspected, first_seen, last_seen)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(name) DO UPDATE SET
                aggro = CASE WHEN ? IS NOT NULL THEN excluded.aggro ELSE mobs.aggro END,
                consider_text = COALESCE(excluded.consider_text, mobs.consider_text),
                mob_alignment = COALESCE(excluded.mob_alignment, mobs.mob_alignment),
                mob_level = COALESCE(excluded.mob_level, mobs.mob_level),
                equipment_inspected = CASE WHEN ? IS NOT NULL THEN MAX(mobs.equipment_inspected, excluded.equipment_inspected) ELSE mobs.equipment_inspected END,
                last_seen = excluded.last_seen
            """,
            (clean_name, aggro_val, consider_text, mob_alignment, mob_level, eq_val, now, now, aggro, equipment_inspected),
        )
        self.conn.commit()

    def get_mob(self, name: str) -> Optional[dict[str, Any]]:
        clean_name = clean_mob_presence_name(name) or name.strip()
        row = self.conn.execute(
            "SELECT * FROM mobs WHERE LOWER(name) = LOWER(?)",
            (clean_name,),
        ).fetchone()
        return dict(row) if row else None

    def record_mob_spawn(
        self,
        mob_name: str,
        room_key: str,
        room_vnum: Optional[int],
        area: str,
        *,
        source: str = "room_look",
        state: str = "confirmed_present",
        confidence: Optional[float] = None,
        now_utc: Optional[float] = None,
    ) -> Optional[float]:
        """Record a room-level mob sighting and learn empirical respawn intervals on reappearance after kill."""
        clean_name = clean_mob_presence_name(mob_name) or str(mob_name or "").strip()
        if not clean_name or not room_key or is_non_mob_entity(clean_name) or is_non_mob_entity(mob_name):
            return None
        norm_name, _, _ = normalize_mob_identity(clean_name)
        eff_norm = norm_name or clean_name.lower()
        now_iso = utc_now_iso()
        now_ts = float(now_utc if now_utc is not None else self._now_utc())
        eff_area = str(area or "Unknown Area")

        existing = self.conn.execute(
            "SELECT * FROM mob_spawns WHERE mob_name = ? AND room_key = ?",
            (clean_name, room_key),
        ).fetchone()
        if existing is None:
            existing = self.conn.execute(
                "SELECT * FROM mob_spawns WHERE norm_mob_name = ? AND room_key = ? ORDER BY seen_count DESC LIMIT 1",
                (eff_norm, room_key),
            ).fetchone()

        observed_respawn_sec: Optional[float] = None
        if existing is None:
            init_conf = float(confidence if confidence is not None else (0.75 if state == "confirmed_present" else 0.5))
            self.conn.execute(
                """
                INSERT INTO mob_spawns (
                    mob_name, room_key, room_vnum, area, seen_count, last_seen,
                    norm_mob_name, state, source, confidence, absent_count, kill_count,
                    first_seen, last_confirmed_sighting_ts
                ) VALUES (?, ?, ?, ?, 1, ?, ?, ?, ?, ?, 0, 0, ?, ?)
                """,
                (
                    clean_name,
                    room_key,
                    room_vnum,
                    eff_area,
                    now_iso,
                    eff_norm,
                    state,
                    source,
                    round(max(0.1, min(1.0, init_conf)), 4),
                    now_iso,
                    now_ts,
                ),
            )
            self.conn.commit()
            return None

        ex_name = str(existing["mob_name"])
        last_kill_ts = existing["last_confirmed_kill_ts"]
        first_respawn_ts = existing["first_subsequent_respawn_ts"]
        prev_state = str(existing["state"] or "")
        respawn_n = int(existing["respawn_sample_count"] or 0)
        prev_avg_respawn = existing["observed_respawn_interval_sec"]
        new_avg_respawn = float(prev_avg_respawn) if prev_avg_respawn is not None else None
        new_respawn_n = respawn_n
        new_respawn_conf = float(existing["respawn_confidence"] or 0.0)
        new_first_respawn_ts = float(first_respawn_ts) if first_respawn_ts is not None else None
        new_state = state

        if (
            last_kill_ts is not None
            and (first_respawn_ts is None or float(last_kill_ts) > float(first_respawn_ts))
            and now_ts > float(last_kill_ts)
        ):
            delta = round(now_ts - float(last_kill_ts), 2)
            if delta > 0.0:
                observed_respawn_sec = delta
                new_respawn_n = respawn_n + 1
                prev_mean = float(prev_avg_respawn or 0.0)
                new_avg_respawn = round(((prev_mean * respawn_n) + delta) / new_respawn_n, 2)
                new_respawn_conf = round(new_respawn_n / (new_respawn_n + 3.0), 4)
                new_first_respawn_ts = now_ts
                new_state = "respawn_confirmed"
        elif prev_state == "absent_or_killed" and state == "confirmed_present":
            new_state = "confirmed_present"

        prev_conf = float(existing["confidence"] or 0.5)
        new_conf = float(confidence) if confidence is not None else min(0.99, prev_conf + 0.08)

        self.conn.execute(
            """
            UPDATE mob_spawns
            SET room_vnum = COALESCE(?, room_vnum),
                area = CASE WHEN ? IS NOT NULL AND ? != 'Unknown Area' THEN ? ELSE area END,
                seen_count = seen_count + 1,
                last_seen = ?,
                norm_mob_name = COALESCE(NULLIF(norm_mob_name, ''), ?),
                state = ?,
                source = COALESCE(?, source),
                confidence = ?,
                last_confirmed_sighting_ts = ?,
                first_subsequent_respawn_ts = COALESCE(?, first_subsequent_respawn_ts),
                observed_respawn_interval_sec = COALESCE(?, observed_respawn_interval_sec),
                respawn_sample_count = ?,
                respawn_confidence = ?
            WHERE mob_name = ? AND room_key = ?
            """,
            (
                room_vnum,
                eff_area,
                eff_area,
                eff_area,
                now_iso,
                eff_norm,
                new_state,
                source,
                round(max(0.1, min(1.0, new_conf)), 4),
                now_ts,
                new_first_respawn_ts,
                new_avg_respawn,
                new_respawn_n,
                new_respawn_conf,
                ex_name,
                room_key,
            ),
        )
        self.conn.commit()
        if observed_respawn_sec is not None:
            try:
                self.record_mob_respawn_observed(
                    ex_name, room_key, clock_ts=now_ts, area=eff_area
                )
            except Exception:
                pass
        return observed_respawn_sec

    def record_mob_absent_or_killed(
        self,
        mob_name: str,
        room_key: Optional[str],
        *,
        reason: str = "absent",
        area: Optional[str] = None,
        now_utc: Optional[float] = None,
    ) -> None:
        """Mark mob absent or killed in room_key without erasing historical spawn evidence."""
        clean_name = clean_mob_presence_name(mob_name) or str(mob_name or "").strip()
        if not clean_name or not room_key:
            return
        norm_name, _, _ = normalize_mob_identity(clean_name)
        eff_norm = norm_name or clean_name.lower()
        now_iso = utc_now_iso()
        now_ts = float(now_utc if now_utc is not None else self._now_utc())
        rm = self.get_room(str(room_key))
        eff_area = str(area or (rm.get("area") if rm else None) or "Unknown Area")
        eff_vnum = rm.get("vnum") if rm else None

        rows = self.conn.execute(
            """
            SELECT * FROM mob_spawns
            WHERE room_key = ? AND (LOWER(mob_name) = LOWER(?) OR norm_mob_name = ?)
            """,
            (str(room_key), clean_name, eff_norm),
        ).fetchall()

        if not rows:
            if reason == "killed":
                self.conn.execute(
                    """
                    INSERT INTO mob_spawns (
                        mob_name, room_key, room_vnum, area, seen_count, last_seen,
                        norm_mob_name, state, source, confidence, absent_count, kill_count,
                        first_seen, last_confirmed_kill_ts
                    ) VALUES (?, ?, ?, ?, 1, ?, ?, 'absent_or_killed', 'combat_kill', 0.65, 0, 1, ?, ?)
                    """,
                    (
                        clean_name,
                        str(room_key),
                        eff_vnum,
                        eff_area,
                        now_iso,
                        eff_norm,
                        now_iso,
                        now_ts,
                    ),
                )
        else:
            for r in rows:
                prev_conf = float(r["confidence"] or 0.5)
                if reason == "killed":
                    self.conn.execute(
                        """
                        UPDATE mob_spawns
                        SET state = 'absent_or_killed',
                            kill_count = kill_count + 1,
                            last_confirmed_kill_ts = ?,
                            last_seen = ?
                        WHERE mob_name = ? AND room_key = ?
                        """,
                        (now_ts, now_iso, r["mob_name"], str(room_key)),
                    )
                else:
                    decayed = round(max(0.15, prev_conf * 0.85), 4)
                    self.conn.execute(
                        """
                        UPDATE mob_spawns
                        SET state = 'absent_or_killed',
                            absent_count = absent_count + 1,
                            last_absent_at_ts = ?,
                            confidence = ?
                        WHERE mob_name = ? AND room_key = ?
                        """,
                        (now_ts, decayed, r["mob_name"], str(room_key)),
                    )
        self.conn.commit()
        if reason == "killed":
            try:
                self.record_mob_kill_at(clean_name, str(room_key), clock_ts=now_ts, area=eff_area)
            except Exception:
                pass
        self.remove_mob_from_room(str(room_key), mob_name=clean_name)

    def record_mob_area_inhabitant(
        self,
        mob_name: str,
        area: str,
        *,
        source: str = "where",
        confidence: float = 0.4,
    ) -> None:
        clean_name = clean_mob_presence_name(mob_name) or str(mob_name or "").strip()
        eff_area = str(area or "").strip()
        if not clean_name or not eff_area or eff_area == "Unknown Area":
            return
        norm_name, _, _ = normalize_mob_identity(clean_name)
        eff_norm = norm_name or clean_name.lower()
        now_iso = utc_now_iso()
        self.conn.execute(
            """
            INSERT INTO mob_areas (norm_mob_name, mob_name, area, source, confidence, seen_count, first_seen, last_seen)
            VALUES (?, ?, ?, ?, ?, 1, ?, ?)
            ON CONFLICT(norm_mob_name, area) DO UPDATE SET
                seen_count = mob_areas.seen_count + 1,
                confidence = MIN(0.85, MAX(mob_areas.confidence, excluded.confidence) + 0.05),
                last_seen = excluded.last_seen
            """,
            (eff_norm, clean_name, eff_area, source, float(confidence), now_iso, now_iso),
        )
        self.conn.commit()

    def get_mob_spawns(
        self,
        mob_name: Optional[str] = None,
        *,
        room_key: Optional[str] = None,
    ) -> list[dict[str, Any]]:
        if mob_name and room_key:
            clean = clean_mob_presence_name(mob_name) or mob_name.strip()
            norm_m, _, _ = normalize_mob_identity(clean)
            rows = self.conn.execute(
                """
                SELECT * FROM mob_spawns
                WHERE room_key = ? AND (LOWER(mob_name) = LOWER(?) OR norm_mob_name = ?)
                ORDER BY seen_count DESC
                """,
                (room_key, clean, norm_m or clean.lower()),
            ).fetchall()
        elif mob_name:
            clean = clean_mob_presence_name(mob_name) or mob_name.strip()
            norm_m, _, _ = normalize_mob_identity(clean)
            rows = self.conn.execute(
                """
                SELECT * FROM mob_spawns
                WHERE LOWER(mob_name) = LOWER(?) OR norm_mob_name = ? OR LOWER(mob_name) LIKE ?
                ORDER BY confidence DESC, seen_count DESC
                """,
                (clean, norm_m or clean.lower(), f"%{norm_m or clean.lower()}%"),
            ).fetchall()
        elif room_key:
            rows = self.conn.execute(
                "SELECT * FROM mob_spawns WHERE room_key = ? ORDER BY seen_count DESC",
                (room_key,),
            ).fetchall()
        else:
            rows = self.conn.execute(
                "SELECT * FROM mob_spawns ORDER BY confidence DESC, seen_count DESC"
            ).fetchall()
        return [dict(r) for r in rows]

    def get_mob_areas(self, mob_name: str) -> list[dict[str, Any]]:
        clean = clean_mob_presence_name(mob_name) or mob_name.strip()
        norm_m, _, _ = normalize_mob_identity(clean)
        rows = self.conn.execute(
            """
            SELECT * FROM mob_areas
            WHERE norm_mob_name = ? OR LOWER(mob_name) = LOWER(?)
            ORDER BY confidence DESC, seen_count DESC
            """,
            (norm_m or clean.lower(), clean),
        ).fetchall()
        return [dict(r) for r in rows]

    def record_kill(
        self,
        mob_name: str,
        room_key: Optional[str],
        room_vnum: Optional[int],
        area: Optional[str],
        xp_gained: int,
        time_to_kill_sec: Optional[float] = None,
        damage_taken: int = 0,
        mob_alignment: Optional[str] = None,
    ) -> None:
        clean_name = clean_mob_presence_name(mob_name) or str(mob_name or "").strip()
        now = utc_now_iso()
        state = self.get_character_state()
        char_name = str(state.get("char_name") or "").strip()
        char_key = char_name.lower() if char_name else "__unassigned__"
        class_name = str(state.get("class_name") or "").strip()
        class_key = class_name.lower() if class_name else "__unassigned__"
        player_level = int(state["level"]) if state.get("level") is not None else None
        columns = {
            row["name"]
            for row in self.conn.execute("PRAGMA table_info(kill_history)").fetchall()
        }
        if {"char_key", "player_level", "class_key"}.issubset(columns):
            self.conn.execute(
                """
                INSERT INTO kill_history (
                    ts, mob_name, room_key, room_vnum, area, xp_gained,
                    time_to_kill_sec, damage_taken, mob_alignment, char_key, player_level, class_key
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    now, clean_name, room_key, room_vnum, area, xp_gained,
                    time_to_kill_sec, damage_taken, mob_alignment, char_key, player_level, class_key,
                ),
            )
        else:
            # Strict, non-migrating DB mode may expose an older schema. Keep the
            # historical row, but it remains unscoped and is never used for ranking.
            self.conn.execute(
                """
                INSERT INTO kill_history (
                    ts, mob_name, room_key, room_vnum, area, xp_gained,
                    time_to_kill_sec, damage_taken, mob_alignment
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (now, clean_name, room_key, room_vnum, area, xp_gained,
                 time_to_kill_sec, damage_taken, mob_alignment),
            )
        baseline_columns = {
            row["name"] for row in self.conn.execute(
                "PRAGMA table_info(mob_xp_baselines_by_character_class)"
            ).fetchall()
        }
        baseline_required = {
            "mob_name", "char_key", "class_key", "player_level",
            "avg_xp", "samples", "updated_at",
        }
        if xp_gained > 0 and player_level is not None and baseline_required.issubset(baseline_columns):
            row = self.conn.execute(
                """
                SELECT avg_xp, samples FROM mob_xp_baselines_by_character_class
                WHERE LOWER(mob_name) = LOWER(?) AND char_key = ? AND class_key = ? AND player_level = ?
                """,
                (clean_name, char_key, class_key, player_level),
            ).fetchone()
            if row:
                samples = int(row["samples"]) + 1
                avg = ((float(row["avg_xp"]) * int(row["samples"])) + xp_gained) / samples
                self.conn.execute(
                    """
                    UPDATE mob_xp_baselines_by_character_class
                    SET avg_xp = ?, samples = ?, updated_at = ?
                    WHERE LOWER(mob_name) = LOWER(?) AND char_key = ? AND class_key = ? AND player_level = ?
                    """,
                    (avg, samples, now, clean_name, char_key, class_key, player_level),
                )
            else:
                self.conn.execute(
                    """
                    INSERT INTO mob_xp_baselines_by_character_class
                    (mob_name, char_key, class_key, player_level, avg_xp, samples, updated_at)
                    VALUES (?, ?, ?, ?, ?, 1, ?)
                    """,
                    (clean_name, char_key, class_key, player_level, float(xp_gained), now),
                )
        self.conn.commit()

    def upsert_item(
        self,
        name: str,
        keywords: str,
        item_type: Optional[str] = None,
        wear_location: Optional[str] = None,
        special_properties: Optional[str] = None,
        weight: Optional[int] = None,
        value: Optional[int] = None,
        level: Optional[int] = None,
        capacity: Optional[str] = None,
        raw_identify_text: Optional[str] = None,
        unrecognized_lines_flagged: bool = False,
        stats: Optional[list[tuple[str, str]]] = None,
        source: Optional[str] = None,
        increment_seen: bool = False,
        origin_mob: Optional[str] = None,
        origin_room_key: Optional[str] = None,
        spells_line: Optional[str] = None,
        seen_char_class: Optional[str] = None,
        seen_char_level: Optional[int] = None,
        needs_review: Optional[bool] = None,
        review_reason: Optional[str] = None,
    ) -> str:
        item_key = f"{name.lower()}::{item_type or ''}::{level if level is not None else ''}::{weight if weight is not None else ''}"
        now = utc_now_iso()
        seen_delta = 1 if increment_seen else 0
        needs_rev_int = 1 if needs_review else 0
        self.conn.execute(
            """
            INSERT INTO items (
                item_key, name, keywords, item_type, wear_location, special_properties,
                weight, value, level, capacity, spells_line, raw_identify_text,
                unrecognized_lines_flagged, origin_mob, origin_room_key, source,
                seen_char_class, seen_char_level, needs_review, review_reason,
                times_seen, first_seen, last_seen
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)
            ON CONFLICT(item_key) DO UPDATE SET
                keywords = COALESCE(NULLIF(excluded.keywords, ''), items.keywords),
                wear_location = COALESCE(excluded.wear_location, items.wear_location),
                special_properties = COALESCE(excluded.special_properties, items.special_properties),
                value = COALESCE(excluded.value, items.value),
                capacity = COALESCE(excluded.capacity, items.capacity),
                spells_line = COALESCE(excluded.spells_line, items.spells_line),
                raw_identify_text = COALESCE(excluded.raw_identify_text, items.raw_identify_text),
                unrecognized_lines_flagged = MAX(items.unrecognized_lines_flagged, excluded.unrecognized_lines_flagged),
                origin_mob = COALESCE(excluded.origin_mob, items.origin_mob),
                origin_room_key = COALESCE(excluded.origin_room_key, items.origin_room_key),
                source = COALESCE(excluded.source, items.source),
                seen_char_class = COALESCE(excluded.seen_char_class, items.seen_char_class),
                seen_char_level = COALESCE(excluded.seen_char_level, items.seen_char_level),
                needs_review = CASE
                    WHEN ? IS NOT NULL THEN ?
                    ELSE items.needs_review
                END,
                review_reason = COALESCE(excluded.review_reason, items.review_reason),
                times_seen = items.times_seen + ?,
                last_seen = excluded.last_seen
            """,
            (
                item_key,
                name,
                keywords,
                item_type,
                wear_location,
                special_properties,
                weight,
                value,
                level,
                capacity,
                spells_line,
                raw_identify_text,
                1 if unrecognized_lines_flagged else 0,
                origin_mob,
                origin_room_key,
                source,
                seen_char_class,
                int(seen_char_level) if seen_char_level is not None else None,
                needs_rev_int,
                review_reason,
                now,
                now,
                needs_rev_int if needs_review is not None else None,
                needs_rev_int if needs_review is not None else None,
                seen_delta,
            ),
        )
        if stats:
            for label, val in stats:
                self.conn.execute(
                    """
                    INSERT OR IGNORE INTO item_stats (item_key, stat_label, stat_value)
                    VALUES (?, ?, ?)
                    """,
                    (item_key, label, val),
                )
        self.conn.commit()
        return item_key

    def record_item_restriction(
        self,
        item_name: str,
        class_name: str,
        reason: str,
        *,
        item_key: Optional[str] = None,
        raw_line: Optional[str] = None,
    ) -> None:
        self.conn.execute(
            """
            INSERT INTO item_restrictions (
                item_key, item_name, class_name, reason, raw_line, created_at
            ) VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(item_name, class_name) DO UPDATE SET
                item_key = COALESCE(excluded.item_key, item_restrictions.item_key),
                reason = excluded.reason,
                raw_line = COALESCE(excluded.raw_line, item_restrictions.raw_line)
            """,
            (
                item_key,
                item_name.strip().lower(),
                class_name.strip().lower(),
                reason.strip(),
                raw_line,
                utc_now_iso(),
            ),
        )
        self.conn.commit()

    def is_item_restricted_for_class(
        self, item_name: str, class_name: Optional[str]
    ) -> bool:
        if not class_name or not item_name:
            return False
        cls_parts = split_class_names(class_name)
        keys = list(dict.fromkeys([class_name.strip().lower(), *(c.lower() for c in cls_parts)]))
        placeholders = ",".join("LOWER(?)" for _ in keys)
        row = self.conn.execute(
            f"""
            SELECT 1 FROM item_restrictions
            WHERE LOWER(item_name) = LOWER(?) AND LOWER(class_name) IN ({placeholders})
            LIMIT 1
            """,
            (item_name.strip(), *keys),
        ).fetchone()
        return row is not None

    def get_item_restrictions(
        self, class_name: Optional[str] = None
    ) -> list[dict[str, Any]]:
        if class_name:
            cls_parts = split_class_names(class_name)
            keys = list(dict.fromkeys([class_name.strip().lower(), *(c.lower() for c in cls_parts)]))
            placeholders = ",".join("LOWER(?)" for _ in keys)
            rows = self.conn.execute(
                f"SELECT * FROM item_restrictions WHERE LOWER(class_name) IN ({placeholders}) ORDER BY created_at DESC",
                tuple(keys),
            ).fetchall()
        else:
            rows = self.conn.execute(
                "SELECT * FROM item_restrictions ORDER BY created_at DESC"
            ).fetchall()
        return [dict(r) for r in rows]

    def record_mob_drop(self, mob_name: str, item_name: str) -> None:
        self.conn.execute(
            """
            INSERT INTO mob_drops (mob_name, item_name, drop_count, last_seen)
            VALUES (?, ?, 1, ?)
            ON CONFLICT(mob_name, item_name) DO UPDATE SET
                drop_count = mob_drops.drop_count + 1,
                last_seen = excluded.last_seen
            """,
            (mob_name, item_name.strip(), utc_now_iso()),
        )
        self.conn.commit()

    def upsert_shop(
        self,
        shopkeeper: str,
        room_key: Optional[str],
        room_vnum: Optional[int],
        area: Optional[str],
        raw_list_text: str,
    ) -> str:
        shop_key = f"{room_key or room_vnum or 'unknown'}::{shopkeeper}"
        self.conn.execute(
            """
            INSERT INTO shops (shop_key, shopkeeper, room_key, room_vnum, area, raw_list_text, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(shop_key) DO UPDATE SET
                raw_list_text = excluded.raw_list_text,
                updated_at = excluded.updated_at
            """,
            (shop_key, shopkeeper, room_key, room_vnum, area, raw_list_text, utc_now_iso()),
        )
        self.conn.commit()
        return shop_key

    def upsert_shop_item(
        self,
        shop_key: str,
        item_name: str,
        price: int,
        currency: str,
        level: Optional[int],
        qty_text: Optional[str],
        raw_line: str,
        charisma_seen: Optional[int] = None,
    ) -> None:
        self.conn.execute(
            """
            INSERT OR IGNORE INTO shops (shop_key, shopkeeper, room_key, room_vnum, area, raw_list_text, updated_at)
            VALUES (?, ?, NULL, NULL, NULL, '', ?)
            """,
            (shop_key, shop_key.split("::")[-1] or "merchant", utc_now_iso()),
        )
        self.conn.execute(
            """
            INSERT INTO shop_items (shop_key, item_name, price, currency, level, qty_text, raw_line, charisma_seen, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(shop_key, item_name, price) DO UPDATE SET
                currency = excluded.currency,
                level = COALESCE(excluded.level, shop_items.level),
                qty_text = COALESCE(excluded.qty_text, shop_items.qty_text),
                raw_line = excluded.raw_line,
                charisma_seen = COALESCE(excluded.charisma_seen, shop_items.charisma_seen),
                updated_at = excluded.updated_at
            """,
            (shop_key, item_name, price, currency, level, qty_text, raw_line, charisma_seen, utc_now_iso()),
        )
        self.conn.commit()

    def log_combat_event(
        self,
        event_type: str,
        message_plain: str,
        actor: Optional[str] = None,
        target: Optional[str] = None,
        verb: Optional[str] = None,
        room_vnum: Optional[int] = None,
    ) -> None:
        self.conn.execute(
            """
            INSERT INTO combat_events (ts, event_type, actor, target, verb, message_plain, room_vnum)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (utc_now_iso(), event_type, actor, target, verb, message_plain, room_vnum),
        )
        self.conn.commit()

    def set_kv(self, key: str, value: Any) -> None:
        self.conn.execute(
            """
            INSERT INTO bot_kv (key, value_json, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET
                value_json = excluded.value_json,
                updated_at = excluded.updated_at
            """,
            (key, json.dumps(value), utc_now_iso()),
        )
        self.conn.commit()

    def get_kv(self, key: str, default: Any = None) -> Any:
        row = self.conn.execute(
            "SELECT value_json FROM bot_kv WHERE key = ?", (key,)
        ).fetchone()
        if not row:
            return default
        return json.loads(row["value_json"])

    def _class_kv_key(self, key: str) -> str:
        state = self.get_character_state()
        char_name = str(state.get("char_name") or "").strip().lower() or "__unassigned__"
        class_name = str(state.get("class_name") or "").strip().lower() or "__unassigned__"
        return f"class_state:{char_name}:{class_name}:{str(key).strip()}"

    def set_class_kv(self, key: str, value: Any) -> None:
        self.set_kv(self._class_kv_key(key), value)

    def get_class_kv(self, key: str, default: Any = None) -> Any:
        return self.get_kv(self._class_kv_key(key), default)

    def get_character_class_scope_key(
        self, scope: str = "global", *, player_state: Optional[dict[str, Any]] = None
    ) -> Optional[str]:
        """Return an adaptive scope unique to the active character and class."""
        state = player_state if player_state is not None else self.get_character_state()
        char_key = str(state.get("char_name") or "").strip().lower()
        class_key = str(state.get("class_name") or "").strip().lower()
        if not char_key or not class_key:
            return None
        raw_scope = str(scope or "global").strip().lower() or "global"
        return f"character_class:{char_key}:{class_key}|{raw_scope}"

    def get_character_class_xp_baseline(
        self, mob_name: str, *, player_state: Optional[dict[str, Any]] = None
    ) -> Optional[dict[str, Any]]:
        """Return only this character/class/current-level observed XP baseline."""
        state = player_state if player_state is not None else self.get_character_state()
        char_name = str(state.get("char_name") or "").strip().lower()
        class_name = str(state.get("class_name") or "").strip().lower()
        level = state.get("level")
        if not char_name or not class_name or level is None:
            return None
        try:
            level = int(level)
        except (TypeError, ValueError):
            return None
        if level <= 0:
            return None
        exists = self.conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='mob_xp_baselines_by_character_class'"
        ).fetchone()
        if not exists:
            return None
        baseline_columns = {
            r["name"] for r in self.conn.execute(
                "PRAGMA table_info(mob_xp_baselines_by_character_class)"
            ).fetchall()
        }
        if not {"mob_name", "char_key", "class_key", "player_level", "avg_xp", "samples", "updated_at"}.issubset(baseline_columns):
            return None
        row = self.conn.execute(
            """SELECT avg_xp, samples, updated_at FROM mob_xp_baselines_by_character_class
               WHERE LOWER(mob_name) = LOWER(?) AND char_key = ? AND class_key = ? AND player_level = ?""",
            (str(mob_name).strip(), char_name, class_name, level),
        ).fetchone()
        return dict(row) if row else None

    def get_latest_character_class_kill(
        self, mob_name: str, *, player_state: Optional[dict[str, Any]] = None
    ) -> Optional[dict[str, Any]]:
        """Return a kill observation only for the active character/class/current level."""
        state = player_state if player_state is not None else self.get_character_state()
        char_name = str(state.get("char_name") or "").strip().lower()
        class_name = str(state.get("class_name") or "").strip().lower()
        level = state.get("level")
        if not char_name or not class_name or level is None:
            return None
        try:
            level = int(level)
        except (TypeError, ValueError):
            return None
        if level <= 0:
            return None
        columns = {r["name"] for r in self.conn.execute("PRAGMA table_info(kill_history)").fetchall()}
        if not {"char_key", "class_key", "player_level"}.issubset(columns):
            return None
        row = self.conn.execute(
            """SELECT * FROM kill_history
               WHERE LOWER(mob_name) = LOWER(?) AND char_key = ? AND class_key = ? AND player_level = ?
               ORDER BY id DESC LIMIT 1""",
            (str(mob_name).strip(), char_name, class_name, level),
        ).fetchone()
        return dict(row) if row else None

    def get_character_class_kill_counts(self) -> list[dict[str, Any]]:
        """Aggregate kill counts only for the active character and class."""
        state = self.get_character_state()
        char_key = str(state.get("char_name") or "").strip().lower()
        class_key = str(state.get("class_name") or "").strip().lower()
        if not char_key or not class_key:
            return []
        columns = {r["name"] for r in self.conn.execute("PRAGMA table_info(kill_history)").fetchall()}
        if not {"char_key", "class_key"}.issubset(columns):
            return []
        rows = self.conn.execute(
            """SELECT mob_name, area, COUNT(*) AS c FROM kill_history
               WHERE char_key = ? AND class_key = ? GROUP BY mob_name, area""",
            (char_key, class_key),
        ).fetchall()
        return [dict(r) for r in rows]

    def count_character_class_kills(self, *, player_state: Optional[dict[str, Any]] = None) -> int:
        """Count kill observations for one character/class, excluding unattributed legacy rows."""
        state = player_state if player_state is not None else self.get_character_state()
        char_key = str(state.get("char_name") or "").strip().lower()
        class_key = str(state.get("class_name") or "").strip().lower()
        if not char_key or not class_key:
            return 0
        columns = {r["name"] for r in self.conn.execute("PRAGMA table_info(kill_history)").fetchall()}
        if not {"char_key", "class_key"}.issubset(columns):
            return 0
        row = self.conn.execute(
            "SELECT COUNT(*) AS c FROM kill_history WHERE char_key = ? AND class_key = ?",
            (char_key, class_key),
        ).fetchone()
        return int(row["c"] or 0) if row else 0


    def count_character_class_encounters(self, *, player_state: Optional[dict[str, Any]] = None) -> int:
        """Count encounter and legacy combat records for one character/class only."""
        state = player_state if player_state is not None else self.get_character_state()
        char_key = str(state.get("char_name") or "").strip().lower()
        class_key = str(state.get("class_name") or "").strip().lower()
        if not char_key or not class_key:
            return 0
        total = 0
        for table in ("mob_encounters", "combat_logs"):
            columns = {r["name"] for r in self.conn.execute(f"PRAGMA table_info({table})").fetchall()}
            if not {"char_key", "class_key"}.issubset(columns):
                continue
            row = self.conn.execute(
                f"SELECT COUNT(*) AS c FROM {table} WHERE char_key = ? AND class_key = ?",
                (char_key, class_key),
            ).fetchone()
            total += int(row["c"] or 0) if row else 0
        return total


    def insert_combat_log(
        self,
        *,
        mob_name: str,
        room_key: Optional[str],
        room_vnum: Optional[int],
        area: Optional[str],
        actions: list[str],
        damage_dealt_events: int,
        damage_taken: int,
        resource_type: Optional[str],
        resource_used: int,
        resource_gained: int,
        time_to_kill_sec: float,
        rounds: int,
        xp_gained: int,
        result: str,
        notes: Optional[str] = None,
    ) -> int:
        state = self.get_character_state()
        char_name = str(state.get("char_name") or "").strip()
        class_name = str(state.get("class_name") or "").strip()
        char_key = char_name.lower() if char_name else "__unassigned__"
        class_key = class_name.lower() if class_name else "__unassigned__"
        columns = {
            row["name"] for row in self.conn.execute("PRAGMA table_info(combat_logs)").fetchall()
        }
        values = (
            utc_now_iso(), mob_name, room_key, room_vnum, area, json.dumps(actions),
            damage_dealt_events, damage_taken, resource_type, resource_used,
            resource_gained, time_to_kill_sec, rounds, xp_gained, result, notes,
        )
        if "char_key" in columns and "class_key" in columns:
            cur = self.conn.execute(
                """
                INSERT INTO combat_logs (
                    ts, mob_name, room_key, room_vnum, area, actions_json,
                    damage_dealt_events, damage_taken, resource_type, resource_used,
                    resource_gained, time_to_kill_sec, rounds, xp_gained, result, notes, char_key, class_key
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (*values, char_key, class_key),
            )
        else:
            cur = self.conn.execute(
                """
                INSERT INTO combat_logs (
                    ts, mob_name, room_key, room_vnum, area, actions_json,
                    damage_dealt_events, damage_taken, resource_type, resource_used,
                    resource_gained, time_to_kill_sec, rounds, xp_gained, result, notes
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                values,
            )
        self.conn.commit()
        return int(cur.lastrowid)

    def get_combat_logs(
        self, mob_name: Optional[str] = None, limit: Optional[int] = None
    ) -> list[dict[str, Any]]:
        columns = {
            row["name"] for row in self.conn.execute("PRAGMA table_info(combat_logs)").fetchall()
        }
        if "char_key" not in columns or "class_key" not in columns:
            return []
        state = self.get_character_state()
        char_name = str(state.get("char_name") or "").strip()
        class_name = str(state.get("class_name") or "").strip()
        if not char_name or not class_name:
            return []
        char_key = char_name.lower()
        class_key = class_name.lower()
        clauses = ["char_key = ?", "class_key = ?"]
        params: list[Any] = [char_key, class_key]
        if mob_name:
            clauses.append("mob_name = ?")
            params.append(mob_name)
        sql = "SELECT * FROM combat_logs WHERE " + " AND ".join(clauses)
        if limit is not None:
            # Fetch the newest N rows, then restore chronological order for consumers.
            sql += " ORDER BY id DESC LIMIT ?"
            params.append(int(limit))
            rows = list(self.conn.execute(sql, tuple(params)).fetchall())
            rows.reverse()
        else:
            sql += " ORDER BY id ASC"
            rows = self.conn.execute(sql, tuple(params)).fetchall()
        return [dict(row) for row in rows]

    def record_variety_cycle(
        self,
        *,
        target_mob: str,
        baseline_xp: float,
        trigger_xp: int,
        mobs_killed_count: int,
        easy_mobs: list[str],
        post_test_xp: Optional[int],
        xp_recovered: bool,
        notes: Optional[str] = None,
    ) -> int:
        state = self.get_character_state()
        char_name = str(state.get("char_name") or "").strip()
        class_name = str(state.get("class_name") or "").strip()
        char_key = char_name.lower() if char_name else None
        class_key = class_name.lower() if class_name else None
        cur = self.conn.execute(
            """
            INSERT INTO variety_cycles (
                ts, target_mob, baseline_xp, trigger_xp, mobs_killed_count,
                easy_mobs_json, post_test_xp, xp_recovered, notes, char_key, class_key
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                utc_now_iso(),
                target_mob,
                baseline_xp,
                trigger_xp,
                mobs_killed_count,
                json.dumps(easy_mobs),
                post_test_xp,
                1 if xp_recovered else 0,
                notes,
                char_key,
                class_key,
            ),
        )
        self.conn.commit()
        return int(cur.lastrowid)

    def record_corpse_recovery_log(
        self,
        *,
        death_room_vnum: Optional[int],
        death_room_key: Optional[str],
        recall_vnum: Optional[int],
        method: str,
        path_steps: int,
        elapsed_sec: float,
        outcome: str,
        notes: Optional[str] = None,
    ) -> int:
        cur = self.conn.execute(
            """
            INSERT INTO corpse_recovery_logs (
                ts, death_room_vnum, death_room_key, recall_vnum, method,
                path_steps, elapsed_sec, outcome, notes
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                utc_now_iso(),
                death_room_vnum,
                death_room_key,
                recall_vnum,
                method,
                path_steps,
                elapsed_sec,
                outcome,
                notes,
            ),
        )
        self.conn.commit()
        return int(cur.lastrowid)

    def upsert_class_refill_method(
        self,
        class_name: str,
        command: str,
        resource_type: str = "bp",
        source: str = "combat_log",
        increment_success: bool = False,
    ) -> None:
        inc = 1 if increment_success else 0
        self.conn.execute(
            """
            INSERT INTO class_refill_methods (
                class_name, command, resource_type, source, success_count, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(class_name, command) DO UPDATE SET
                resource_type = excluded.resource_type,
                source = excluded.source,
                success_count = class_refill_methods.success_count + ?,
                updated_at = excluded.updated_at
            """,
            (
                class_name.strip().lower(),
                command.strip().lower(),
                resource_type.lower(),
                source,
                inc,
                utc_now_iso(),
                inc,
            ),
        )
        self.conn.commit()

    def get_class_refill_methods(self, class_name: Optional[str]) -> list[dict[str, Any]]:
        if not class_name:
            return []
        cls_parts = split_class_names(class_name)
        keys = list(dict.fromkeys([class_name.strip().lower(), *(c.lower() for c in cls_parts)]))
        placeholders = ",".join("LOWER(?)" for _ in keys)
        rows = self.conn.execute(
            f"""
            SELECT * FROM class_refill_methods
            WHERE LOWER(class_name) IN ({placeholders})
            ORDER BY success_count DESC, command ASC
            """,
            tuple(keys),
        ).fetchall()
        return [dict(r) for r in rows]

    def get_unlocked_skills(
        self, class_name: Optional[str], level: Optional[int]
    ) -> list[dict[str, Any]]:
        if not class_name:
            return []
        lvl = int(level) if level is not None else 0
        cls_parts = split_class_names(class_name)
        keys = list(dict.fromkeys([class_name.strip().lower(), *(c.lower() for c in cls_parts)]))
        placeholders = ",".join("LOWER(?)" for _ in keys)
        rows = self.conn.execute(
            f"""
            SELECT * FROM skills
            WHERE LOWER(class) IN ({placeholders}) AND level <= ?
            ORDER BY level ASC, type ASC, name ASC
            """,
            (*keys, lvl),
        ).fetchall()
        # Deduplicate across multiclass overlap keeping earliest unlock level
        dedup: dict[str, dict[str, Any]] = {}
        for r in rows:
            d = dict(r)
            nm = str(d.get("name") or "").strip().lower()
            if not nm:
                continue
            if nm not in dedup or int(d.get("level") or 0) < int(dedup[nm].get("level") or 0):
                dedup[nm] = d
        return sorted(dedup.values(), key=lambda d: (int(d.get("level") or 0), str(d.get("type") or ""), str(d.get("name") or "").lower()))

    def upsert_character_skill(
        self,
        *,
        char_name: str,
        class_name: str,
        skill_type: str,
        skill_name: str,
        unlocked_level: int,
        current_pct: int,
        adept_pct: int,
        category: str,
        min_pos: Optional[str] = None,
        required_style: Optional[str] = None,
        trainer_capped: Optional[bool] = None,
        trainer_cap_pct: Optional[int] = None,
        overwrite_pct: bool = False,
        practice_verified: Optional[bool] = None,
        last_practiced_at: Optional[str] = None,
        last_verified_at: Optional[str] = None,
        practice_failed_reason: Optional[str] = None,
        deferred_until_utc: Optional[float] = None,
        clear_deferral: bool = False,
    ) -> None:
        tc_val = 1 if trainer_capped else (0 if trainer_capped is False else None)
        pv_val = 1 if practice_verified else (0 if practice_verified is False else None)
        ow_flag = 1 if overwrite_pct else 0
        clr_flag = 1 if clear_deferral else 0
        min_pos_clean = min_pos.strip().lower() if isinstance(min_pos, str) and min_pos.strip() else None
        req_style_clean = required_style.strip().lower() if isinstance(required_style, str) and required_style.strip() else None
        now_iso = utc_now_iso()
        self.conn.execute(
            """
            INSERT INTO character_skills (
                char_name, class_name, skill_type, skill_name, unlocked_level,
                current_pct, adept_pct, category, min_pos, required_style,
                trainer_capped, trainer_cap_pct,
                practice_verified, last_practiced_at, last_verified_at,
                practice_failed_reason, deferred_until_utc, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, COALESCE(?, 0), ?, COALESCE(?, 0), ?, ?, ?, ?, ?)
            ON CONFLICT(char_name, class_name, skill_name) DO UPDATE SET
                skill_type = excluded.skill_type,
                unlocked_level = MIN(character_skills.unlocked_level, excluded.unlocked_level),
                current_pct = CASE
                    WHEN ? = 1 THEN excluded.current_pct
                    ELSE MAX(character_skills.current_pct, excluded.current_pct)
                END,
                adept_pct = excluded.adept_pct,
                category = excluded.category,
                min_pos = COALESCE(excluded.min_pos, character_skills.min_pos),
                required_style = COALESCE(excluded.required_style, character_skills.required_style),
                trainer_capped = COALESCE(?, character_skills.trainer_capped),
                trainer_cap_pct = COALESCE(?, character_skills.trainer_cap_pct),
                practice_verified = CASE
                    WHEN ? IS NOT NULL THEN ?
                    ELSE character_skills.practice_verified
                END,
                last_practiced_at = COALESCE(?, character_skills.last_practiced_at),
                last_verified_at = COALESCE(?, character_skills.last_verified_at),
                practice_failed_reason = CASE
                    WHEN ? = 1 THEN NULL
                    ELSE COALESCE(?, character_skills.practice_failed_reason)
                END,
                deferred_until_utc = CASE
                    WHEN ? = 1 THEN NULL
                    ELSE COALESCE(?, character_skills.deferred_until_utc)
                END,
                updated_at = excluded.updated_at
            """,
            (
                char_name.strip(),
                class_name.strip(),
                skill_type,
                skill_name.strip().lower(),
                int(unlocked_level),
                int(current_pct),
                int(adept_pct),
                category,
                min_pos_clean,
                req_style_clean,
                tc_val,
                trainer_cap_pct,
                pv_val,
                last_practiced_at,
                last_verified_at,
                None if clear_deferral else practice_failed_reason,
                None if clear_deferral else deferred_until_utc,
                now_iso,
                ow_flag,
                tc_val,
                trainer_cap_pct,
                pv_val,
                pv_val,
                last_practiced_at,
                last_verified_at,
                clr_flag,
                practice_failed_reason,
                clr_flag,
                deferred_until_utc,
            ),
        )
        self.conn.commit()

    def record_skill_practice_outcome(
        self,
        *,
        char_name: str,
        class_name: str,
        skill_name: str,
        current_pct: Optional[int] = None,
        practice_verified: Optional[bool] = None,
        failed_reason: Optional[str] = None,
        deferred_until_utc: Optional[float] = None,
        skill_type: str = "Skill",
        unlocked_level: int = 1,
        adept_pct: int = 95,
        category: str = "utility",
        practiced_now: bool = False,
        clear_deferral: bool = False,
    ) -> None:
        sk_low = skill_name.strip().lower()
        existing = self.get_character_skill_record(char_name, class_name, sk_low)
        eff_pct = int(current_pct) if current_pct is not None else (int(existing["current_pct"]) if existing else 0)
        eff_lvl = int(existing["unlocked_level"]) if existing else int(unlocked_level)
        eff_adept = int(existing["adept_pct"]) if existing else int(adept_pct)
        eff_type = str(existing["skill_type"]) if existing else skill_type
        eff_cat = str(existing["category"]) if existing else category
        now_iso = utc_now_iso()
        self.upsert_character_skill(
            char_name=char_name,
            class_name=class_name,
            skill_type=eff_type,
            skill_name=sk_low,
            unlocked_level=eff_lvl,
            current_pct=eff_pct,
            adept_pct=eff_adept,
            category=eff_cat,
            overwrite_pct=(current_pct is not None),
            practice_verified=practice_verified,
            last_practiced_at=now_iso if practiced_now else None,
            last_verified_at=now_iso if practice_verified else None,
            practice_failed_reason=failed_reason,
            deferred_until_utc=deferred_until_utc,
            clear_deferral=clear_deferral,
        )

    def mark_skill_trainer_capped(
        self,
        *,
        char_name: str,
        class_name: str,
        skill_name: str,
        cap_pct: Optional[int] = None,
        skill_type: str = "Skill",
        unlocked_level: int = 1,
        adept_pct: int = 95,
        category: str = "utility",
    ) -> None:
        sk_low = skill_name.strip().lower()
        existing = self.conn.execute(
            """
            SELECT current_pct, adept_pct FROM character_skills
            WHERE LOWER(char_name) = LOWER(?) AND LOWER(class_name) = LOWER(?) AND LOWER(skill_name) = LOWER(?)
            LIMIT 1
            """,
            (char_name.strip(), class_name.strip(), sk_low),
        ).fetchone()
        eff_cur = int(existing["current_pct"]) if existing else int(cap_pct or 0)
        eff_adept = int(existing["adept_pct"]) if existing else int(adept_pct)
        eff_cap = int(cap_pct) if cap_pct is not None else eff_cur
        self.upsert_character_skill(
            char_name=char_name,
            class_name=class_name,
            skill_type=skill_type,
            skill_name=sk_low,
            unlocked_level=unlocked_level,
            current_pct=eff_cur,
            adept_pct=eff_adept,
            category=category,
            trainer_capped=True,
            trainer_cap_pct=eff_cap,
            practice_verified=True,
            last_verified_at=utc_now_iso(),
        )

    def get_character_skills(
        self, char_name: Optional[str], class_name: Optional[str]
    ) -> list[dict[str, Any]]:
        if not char_name or not class_name:
            return []
        cls_parts = split_class_names(class_name)
        keys = list(dict.fromkeys([class_name.strip().lower(), *(c.lower() for c in cls_parts)]))
        placeholders = ",".join("LOWER(?)" for _ in keys)
        rows = self.conn.execute(
            f"""
            SELECT * FROM character_skills
            WHERE LOWER(char_name) = LOWER(?) AND LOWER(class_name) IN ({placeholders})
            ORDER BY unlocked_level ASC, skill_name ASC
            """,
            (char_name.strip(), *keys),
        ).fetchall()
        return [dict(r) for r in rows]

    def upsert_skill_performance(
        self,
        *,
        class_name: str,
        skill_name: str,
        uses_delta: int = 0,
        wins_delta: int = 0,
        fails_delta: int = 0,
        damage_events_delta: int = 0,
        resource_used_delta: int = 0,
        ttk_delta: float = 0.0,
        xp_delta: int = 0,
        waste_delta: int = 0,
        priority_score: float = 1.0,
    ) -> None:
        self.conn.execute(
            """
            INSERT INTO skill_performance (
                class_name, skill_name, uses, wins, fails,
                total_damage_events, total_resource_used, total_ttk_sec,
                total_xp_gained, waste_events, priority_score, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(class_name, skill_name) DO UPDATE SET
                uses = skill_performance.uses + excluded.uses,
                wins = skill_performance.wins + excluded.wins,
                fails = skill_performance.fails + excluded.fails,
                total_damage_events = skill_performance.total_damage_events + excluded.total_damage_events,
                total_resource_used = skill_performance.total_resource_used + excluded.total_resource_used,
                total_ttk_sec = skill_performance.total_ttk_sec + excluded.total_ttk_sec,
                total_xp_gained = skill_performance.total_xp_gained + excluded.total_xp_gained,
                waste_events = skill_performance.waste_events + excluded.waste_events,
                priority_score = excluded.priority_score,
                updated_at = excluded.updated_at
            """,
            (
                class_name.strip().lower(),
                skill_name.strip().lower(),
                uses_delta,
                wins_delta,
                fails_delta,
                damage_events_delta,
                resource_used_delta,
                ttk_delta,
                xp_delta,
                waste_delta,
                float(priority_score),
                utc_now_iso(),
            ),
        )
        self.conn.commit()

    def get_skill_performance(self, class_name: Optional[str]) -> list[dict[str, Any]]:
        if not class_name:
            return []
        cls_parts = split_class_names(class_name)
        keys = list(dict.fromkeys([class_name.strip().lower(), *(c.lower() for c in cls_parts)]))
        placeholders = ",".join("LOWER(?)" for _ in keys)
        rows = self.conn.execute(
            f"""
            SELECT * FROM skill_performance
            WHERE LOWER(class_name) IN ({placeholders})
            ORDER BY priority_score DESC, skill_name ASC
            """,
            tuple(keys),
        ).fetchall()
        return [dict(r) for r in rows]

    def get_item_with_stats(self, item_key: str) -> Optional[dict[str, Any]]:
        row = self.conn.execute(
            "SELECT * FROM items WHERE item_key = ?", (item_key,)
        ).fetchone()
        if not row:
            return None
        data = dict(row)
        stats = self.conn.execute(
            "SELECT stat_label, stat_value FROM item_stats WHERE item_key = ?",
            (item_key,),
        ).fetchall()
        data["stats"] = [(r["stat_label"], r["stat_value"]) for r in stats]
        return data

    def find_items_by_name_or_keyword(self, query: str) -> list[dict[str, Any]]:
        q = query.strip().lower()
        rows = self.conn.execute(
            """
            SELECT * FROM items
            WHERE LOWER(name) = ? OR LOWER(keywords) = ? OR LOWER(name) LIKE ?
            ORDER BY last_seen DESC
            """,
            (q, q, f"%{q}%"),
        ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            item = dict(r)
            stats = self.conn.execute(
                "SELECT stat_label, stat_value FROM item_stats WHERE item_key = ?",
                (item["item_key"],),
            ).fetchall()
            item["stats"] = [(s["stat_label"], s["stat_value"]) for s in stats]
            out.append(item)
        return out

    def upsert_equipped_gear(
        self,
        *,
        slot: str,
        item_key: Optional[str],
        item_name: str,
        keyword: str,
        score: float,
    ) -> None:
        self.conn.execute(
            """
            INSERT INTO equipped_gear (slot, item_key, item_name, keyword, score, updated_at)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(slot) DO UPDATE SET
                item_key = excluded.item_key,
                item_name = excluded.item_name,
                keyword = excluded.keyword,
                score = excluded.score,
                updated_at = excluded.updated_at
            """,
            (slot.strip().lower(), item_key, item_name, keyword, float(score), utc_now_iso()),
        )
        self.conn.commit()

    def get_equipped_gear(self, slot: Optional[str] = None) -> list[dict[str, Any]]:
        if slot is not None:
            rows = self.conn.execute(
                "SELECT * FROM equipped_gear WHERE LOWER(slot) = LOWER(?)",
                (slot,),
            ).fetchall()
        else:
            rows = self.conn.execute(
                "SELECT * FROM equipped_gear ORDER BY slot ASC"
            ).fetchall()
        return [dict(r) for r in rows]

    def remove_equipped_gear(self, slot: str) -> None:
        self.conn.execute(
            "DELETE FROM equipped_gear WHERE LOWER(slot) = LOWER(?)",
            (slot.strip(),),
        )
        self.conn.commit()

    def replace_gear_want_list(self, entries: list[dict[str, Any]]) -> None:
        self.conn.execute("DELETE FROM gear_want_list")
        now = utc_now_iso()
        for rank, entry in enumerate(entries, start=1):
            self.conn.execute(
                """
                INSERT INTO gear_want_list (
                    item_name, item_key, slot, score, source_type,
                    source_detail, priority_rank, acquired, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    entry["item_name"],
                    entry.get("item_key"),
                    entry.get("slot"),
                    float(entry.get("score", 0.0)),
                    entry["source_type"],
                    entry.get("source_detail"),
                    rank,
                    1 if entry.get("acquired") else 0,
                    now,
                ),
            )
        self.conn.commit()

    def get_gear_want_list(self) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM gear_want_list ORDER BY priority_rank ASC, score DESC"
        ).fetchall()
        return [dict(r) for r in rows]

    def get_table_counts_report(self) -> dict[str, int]:
        tables = (
            "help_topics",
            "skills",
            "character_skills",
            "skill_performance",
            "class_crawl_status",
            "areas",
            "deities",
            "quests",
            "quest_givers",
            "quest_completion_logs",
            "quest_patterns",
            "quest_samples",
            "quest_catalog",
            "rating_scale",
            "riddle_bank",
            "clans",
            "socials_headers",
            "rooms",
            "room_exits",
            "secret_discoveries",
            "food_items",
            "command_log",
            "mobs",
            "mob_spawns",
            "kill_history",
            "mob_immunities",
            "items",
            "item_stats",
            "equipped_gear",
            "gear_want_list",
            "mob_drops",
            "shops",
            "shop_items",
            "race_class_allowed",
            "alignment_rules",
            "command_captures",
            "command_registry",
            "combat_events",
            "combat_logs",
            "variety_cycles",
            "corpse_recovery_logs",
            "class_refill_methods",
            "perf_metrics",
            "regen_rooms",
            "boss_fights",
            "consumables",
            "gear_wishlist",
            "level_xp_curve",
            "item_keep",
            "gear_sources",
            "cooking_sources",
            "mob_respawns",
            "keep_ladder_gates",
            "farm_stats",
            "catalogue_coverage",
            "area_ladder",
            "roaming_aggro",
            "knat_entities",
            "knat_budget_log",
            "npc_instructions",
            "lessons",
            "fix_rules",
            "supervisor_events",
            "runs",
            "death_analyses",
            "tactical_overrides",
            "unknown_lines",
            "raw_logs",
            "knowledge_claims",
            "knowledge_claim_evidence",
            "knowledge_unparsed_segments",
        )
        counts: dict[str, int] = {}
        for t in tables:
            row = self.conn.execute(f"SELECT COUNT(*) AS c FROM {t}").fetchone()
            counts[t] = int(row["c"]) if row else 0
        row_bodies = self.conn.execute(
            "SELECT COUNT(*) AS c FROM help_topics WHERE body_plain IS NOT NULL"
        ).fetchone()
        counts["help_topics_with_body"] = int(row_bodies["c"]) if row_bodies else 0
        return counts

    def upsert_zone_metrics(
        self, *, area: str, kills: int, deaths: int, total_xp: int,
        total_time_sec: float, total_resource_used: int, waste_events: int,
        xp_per_hour: float, recent_xp_per_hour: float, trend: float,
    ) -> None:
        state = self.get_character_state()
        char_name = str(state.get("char_name") or "").strip()
        class_name = str(state.get("class_name") or "").strip()
        char_key = char_name.lower() if char_name else "__unassigned__"
        class_key = class_name.lower() if class_name else "__unassigned__"
        self.conn.execute(
            """
            INSERT INTO zone_metrics_by_character_class (
                char_key, class_key, area, kills, deaths, total_xp, total_time_sec,
                total_resource_used, waste_events, xp_per_hour, recent_xp_per_hour,
                trend, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(char_key, class_key, area) DO UPDATE SET
                kills=excluded.kills, deaths=excluded.deaths, total_xp=excluded.total_xp,
                total_time_sec=excluded.total_time_sec, total_resource_used=excluded.total_resource_used,
                waste_events=excluded.waste_events, xp_per_hour=excluded.xp_per_hour,
                recent_xp_per_hour=excluded.recent_xp_per_hour, trend=excluded.trend,
                updated_at=excluded.updated_at
            """,
            (char_key, class_key, area.strip(), int(kills), int(deaths), int(total_xp),
             float(total_time_sec), int(total_resource_used), int(waste_events),
             float(xp_per_hour), float(recent_xp_per_hour), float(trend), utc_now_iso()),
        )
        self.conn.commit()

    def get_zone_metrics(self, area: Optional[str] = None) -> list[dict[str, Any]]:
        state = self.get_character_state()
        char_name = str(state.get("char_name") or "").strip()
        class_name = str(state.get("class_name") or "").strip()
        char_key = char_name.lower() if char_name else "__unassigned__"
        class_key = class_name.lower() if class_name else "__unassigned__"
        if area is not None:
            rows = self.conn.execute(
                """SELECT * FROM zone_metrics_by_character_class
                   WHERE char_key=? AND class_key=? AND LOWER(area)=LOWER(?)""",
                (char_key, class_key, area.strip()),
            ).fetchall()
        else:
            rows = self.conn.execute(
                """SELECT * FROM zone_metrics_by_character_class
                   WHERE char_key=? AND class_key=?
                   ORDER BY recent_xp_per_hour DESC, xp_per_hour DESC""",
                (char_key, class_key),
            ).fetchall()
        return [dict(row) for row in rows]

    def insert_learning_snapshot(
        self, *, area: Optional[str], xp_per_hour: float, deaths: int,
        waste_events: int, practice_pct_avg: float, gear_score: float, trend: float,
    ) -> int:
        state = self.get_character_state()
        char_name = str(state.get("char_name") or "").strip()
        class_name = str(state.get("class_name") or "").strip()
        char_key = char_name.lower() if char_name else "__unassigned__"
        class_key = class_name.lower() if class_name else "__unassigned__"
        cur = self.conn.execute(
            """INSERT INTO learning_snapshots
               (ts, area, xp_per_hour, deaths, waste_events, practice_pct_avg,
                gear_score, trend, char_key, class_key)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (utc_now_iso(), area, float(xp_per_hour), int(deaths), int(waste_events),
             float(practice_pct_avg), float(gear_score), float(trend), char_key, class_key),
        )
        self.conn.commit()
        return int(cur.lastrowid)

    def get_learning_snapshots(self, limit: int = 50) -> list[dict[str, Any]]:
        state = self.get_character_state()
        char_name = str(state.get("char_name") or "").strip()
        class_name = str(state.get("class_name") or "").strip()
        char_key = char_name.lower() if char_name else "__unassigned__"
        class_key = class_name.lower() if class_name else "__unassigned__"
        rows = self.conn.execute(
            """SELECT * FROM learning_snapshots
               WHERE char_key=? AND class_key=? ORDER BY id DESC LIMIT ?""",
            (char_key, class_key, int(limit)),
        ).fetchall()
        return [dict(row) for row in rows]

    def upsert_level_xp_curve(
        self, *, level: int, xp_needed: int, xp_cur_seen: Optional[int] = None,
        xp_gained_total: Optional[int] = None, observed_xp_per_hour: Optional[float] = None,
        est_time_to_level_sec: Optional[float] = None, best_zone: Optional[str] = None,
        is_bottleneck: Optional[bool] = None, notes: Optional[str] = None,
    ) -> None:
        state = self.get_character_state()
        char_name = str(state.get("char_name") or "").strip()
        class_name = str(state.get("class_name") or "").strip()
        char_key = char_name.lower() if char_name else "__unassigned__"
        class_key = class_name.lower() if class_name else "__unassigned__"
        existing = self.conn.execute(
            """SELECT * FROM level_xp_curve_by_character_class
               WHERE char_key=? AND class_key=? AND level=?""",
            (char_key, class_key, int(level)),
        ).fetchone()
        ex = dict(existing) if existing else {}
        gained = int(xp_gained_total) if xp_gained_total is not None else int(ex.get("xp_gained_total") or 0)
        obs = float(observed_xp_per_hour) if observed_xp_per_hour is not None else float(ex.get("observed_xp_per_hour") or 0.0)
        bottleneck = (1 if is_bottleneck else 0) if is_bottleneck is not None else int(ex.get("is_bottleneck") or 0)
        self.conn.execute(
            """INSERT INTO level_xp_curve_by_character_class
               (char_key, class_key, level, xp_needed, xp_cur_seen, xp_gained_total,
                observed_xp_per_hour, est_time_to_level_sec, best_zone, is_bottleneck, notes, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(char_key, class_key, level) DO UPDATE SET
                xp_needed=MAX(level_xp_curve_by_character_class.xp_needed, excluded.xp_needed),
                xp_cur_seen=COALESCE(excluded.xp_cur_seen, level_xp_curve_by_character_class.xp_cur_seen),
                xp_gained_total=excluded.xp_gained_total,
                observed_xp_per_hour=CASE WHEN excluded.observed_xp_per_hour>0
                    THEN excluded.observed_xp_per_hour ELSE level_xp_curve_by_character_class.observed_xp_per_hour END,
                est_time_to_level_sec=COALESCE(excluded.est_time_to_level_sec, level_xp_curve_by_character_class.est_time_to_level_sec),
                best_zone=COALESCE(excluded.best_zone, level_xp_curve_by_character_class.best_zone),
                is_bottleneck=excluded.is_bottleneck,
                notes=COALESCE(excluded.notes, level_xp_curve_by_character_class.notes),
                updated_at=excluded.updated_at""",
            (char_key, class_key, int(level), int(xp_needed), xp_cur_seen, gained, round(obs, 2),
             round(float(est_time_to_level_sec), 2) if est_time_to_level_sec is not None else None,
             best_zone, bottleneck, notes, utc_now_iso()),
        )
        self.conn.commit()

    def get_level_xp_curve(self) -> list[dict[str, Any]]:
        state = self.get_character_state()
        char_name = str(state.get("char_name") or "").strip()
        class_name = str(state.get("class_name") or "").strip()
        char_key = char_name.lower() if char_name else "__unassigned__"
        class_key = class_name.lower() if class_name else "__unassigned__"
        rows = self.conn.execute(
            """SELECT * FROM level_xp_curve_by_character_class
               WHERE char_key=? AND class_key=? ORDER BY level ASC""",
            (char_key, class_key),
        ).fetchall()
        return [dict(row) for row in rows]

    def record_quest_completion_reward(
        self,
        *,
        quest_name: str,
        area: Optional[str],
        xp_gained: int = 0,
        qp_gained: int = 0,
        gold_gained: int = 0,
        duration_sec: float = 1.0,
        rewards_text: Optional[str] = None,
    ) -> int:
        now = utc_now_iso()
        dur = max(1.0, float(duration_sec))
        state = self.get_character_state()
        char_name = str(state.get("char_name") or "").strip()
        char_key = char_name.lower() if char_name else "__unassigned__"
        class_name = str(state.get("class_name") or "").strip()
        class_key = class_name.lower() if class_name else "__unassigned__"
        columns = {
            row["name"] for row in self.conn.execute("PRAGMA table_info(quest_completion_logs)").fetchall()
        }
        if {"char_key", "class_key"}.issubset(columns):
            cur = self.conn.execute(
                """
                INSERT INTO quest_completion_logs (
                    ts, quest_name, area, xp_gained, qp_gained, gold_gained, duration_sec, rewards_text, char_key, class_key
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    now, quest_name.strip(), area, int(xp_gained), int(qp_gained),
                    int(gold_gained), dur, rewards_text, char_key, class_key,
                ),
            )
        else:
            # Preserve the legacy reward record without treating it as character-local.
            cur = self.conn.execute(
                """
                INSERT INTO quest_completion_logs (
                    ts, quest_name, area, xp_gained, qp_gained, gold_gained, duration_sec, rewards_text
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    now, quest_name.strip(), area, int(xp_gained), int(qp_gained),
                    int(gold_gained), dur, rewards_text,
                ),
            )
        self.conn.execute(
            """
            UPDATE quests
            SET xp_gained = ?,
                qp_gained = ?,
                gold_gained = ?,
                duration_sec = ?,
                completed_at = ?
            WHERE LOWER(name) = LOWER(?)
            """,
            (int(xp_gained), int(qp_gained), int(gold_gained), dur, now, quest_name.strip()),
        )
        self.conn.commit()
        return int(cur.lastrowid)

    def get_quest_completion_logs(self) -> list[dict[str, Any]]:
        state = self.get_character_state()
        char_name = str(state.get("char_name") or "").strip()
        class_name = str(state.get("class_name") or "").strip()
        char_key = char_name.lower() if char_name else "__unassigned__"
        class_key = class_name.lower() if class_name else "__unassigned__"
        rows = self.conn.execute(
            "SELECT * FROM quest_completion_logs WHERE char_key = ? AND class_key = ? ORDER BY id ASC",
            (char_key, class_key),
        ).fetchall()
        return [dict(r) for r in rows]

    # ------------------------------------------------------------------
    # Data-Driven Quest Patterns (Part 2)
    # ------------------------------------------------------------------
    def upsert_quest_pattern(
        self,
        *,
        quest_type: str,
        pattern_regex: str,
        entity_groups: dict[str, Any],
        source_help_keyword: Optional[str] = None,
        status: str = "active",
        priority: int = 100,
        solved_count: Optional[int] = None,
    ) -> int:
        now = utc_now_iso()
        sc = int(solved_count) if solved_count is not None else 0
        self.conn.execute(
            """
            INSERT INTO quest_patterns (
                quest_type, pattern_regex, entity_groups_json, source_help_keyword,
                status, solved_count, priority, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(quest_type, pattern_regex) DO UPDATE SET
                entity_groups_json = excluded.entity_groups_json,
                source_help_keyword = COALESCE(excluded.source_help_keyword, quest_patterns.source_help_keyword),
                status = CASE
                    WHEN quest_patterns.status IN ('active', 'verified') THEN quest_patterns.status
                    ELSE excluded.status
                END,
                priority = MIN(quest_patterns.priority, excluded.priority),
                updated_at = excluded.updated_at
            """,
            (
                quest_type.strip(),
                pattern_regex,
                json.dumps(entity_groups),
                source_help_keyword,
                status,
                sc,
                int(priority),
                now,
                now,
            ),
        )
        self.conn.commit()
        row = self.conn.execute(
            "SELECT id FROM quest_patterns WHERE quest_type = ? AND pattern_regex = ?",
            (quest_type.strip(), pattern_regex),
        ).fetchone()
        return int(row["id"]) if row else 0

    def get_quest_patterns(self, *, include_unverified: bool = False) -> list[dict[str, Any]]:
        if include_unverified:
            rows = self.conn.execute(
                "SELECT * FROM quest_patterns ORDER BY priority ASC, id ASC"
            ).fetchall()
        else:
            rows = self.conn.execute(
                """
                SELECT * FROM quest_patterns
                WHERE status IN ('active', 'verified')
                   OR (status = 'proposed' AND solved_count >= 1)
                ORDER BY priority ASC, id ASC
                """
            ).fetchall()
        return [dict(r) for r in rows]

    def increment_quest_pattern_solved(self, pattern_id: int) -> None:
        now = utc_now_iso()
        self.conn.execute(
            """
            UPDATE quest_patterns
            SET solved_count = solved_count + 1,
                updated_at = ?
            WHERE id = ?
            """,
            (now, int(pattern_id)),
        )
        self.conn.commit()

    # ------------------------------------------------------------------
    # Quest Help Learning & Raw Quest Samples (Part 3)
    # ------------------------------------------------------------------
    def get_quest_help_topics(self) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            """
            SELECT * FROM help_topics
            WHERE body_plain IS NOT NULL AND TRIM(body_plain) != ''
              AND (
                LOWER(primary_keyword) LIKE '%quest%'
                OR LOWER(aliases_json) LIKE '%quest%'
                OR LOWER(body_plain) LIKE '%quest%'
                OR LOWER(body_plain) LIKE '%clerk%'
                OR LOWER(body_plain) LIKE '%reward%'
                OR LOWER(body_plain) LIKE '%assign%'
              )
            ORDER BY min_level ASC, primary_keyword ASC
            """
        ).fetchall()
        return [dict(r) for r in rows]

    def upsert_quest_sample(
        self,
        *,
        text: str,
        area: Optional[str] = None,
        level: Optional[int] = None,
        outcome: str = "pending",
        sample_kind: str = "assignment",
        matched_pattern_id: Optional[int] = None,
        proposed_pattern_id: Optional[int] = None,
        needs_review: bool = False,
    ) -> int:
        clean = text.strip()
        now = utc_now_iso()
        self.conn.execute(
            """
            INSERT INTO quest_samples (
                sample_kind, text, area, level, outcome,
                matched_pattern_id, proposed_pattern_id, needs_review, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(text) DO UPDATE SET
                sample_kind = excluded.sample_kind,
                area = COALESCE(excluded.area, quest_samples.area),
                level = COALESCE(excluded.level, quest_samples.level),
                outcome = excluded.outcome,
                matched_pattern_id = COALESCE(excluded.matched_pattern_id, quest_samples.matched_pattern_id),
                proposed_pattern_id = COALESCE(excluded.proposed_pattern_id, quest_samples.proposed_pattern_id),
                needs_review = excluded.needs_review,
                updated_at = excluded.updated_at
            """,
            (
                sample_kind,
                clean,
                area,
                int(level) if level is not None else None,
                outcome,
                matched_pattern_id,
                proposed_pattern_id,
                1 if needs_review else 0,
                now,
                now,
            ),
        )
        self.conn.commit()
        row = self.conn.execute(
            "SELECT id FROM quest_samples WHERE text = ?", (clean,)
        ).fetchone()
        return int(row["id"]) if row else 0

    # ------------------------------------------------------------------
    # Quest giver / clerk persistence
    # ------------------------------------------------------------------
    def upsert_quest_giver(
        self,
        *,
        room_key: str,
        mob_name: str,
        area: str,
        trigger_text: str,
        requested_phrase: Optional[str] = None,
    ) -> dict[str, Any]:
        """Persist an observed quest clerk without discarding its previous use timestamp."""
        clean_room_key = str(room_key or "").strip()
        clean_mob_name = str(mob_name or "").strip()
        clean_area = str(area or "").strip()
        clean_trigger = str(trigger_text or "").strip()
        if not clean_room_key or not clean_mob_name or not clean_area or not clean_trigger:
            raise ValueError("Quest giver requires room_key, mob_name, area, and trigger_text")
        phrase = str(requested_phrase).strip() if requested_phrase is not None else None
        self.conn.execute(
            """
            INSERT INTO quest_givers (
                room_key, mob_name, area, trigger_text, requested_phrase, last_used, updated_at
            ) VALUES (?, ?, ?, ?, ?, NULL, ?)
            ON CONFLICT(room_key) DO UPDATE SET
                mob_name = excluded.mob_name,
                area = excluded.area,
                trigger_text = excluded.trigger_text,
                requested_phrase = excluded.requested_phrase,
                updated_at = excluded.updated_at
            """,
            (clean_room_key, clean_mob_name, clean_area, clean_trigger, phrase, utc_now_iso()),
        )
        self.conn.commit()
        return self.get_quest_giver_by_room(clean_room_key) or {}

    def get_quest_giver_by_room(self, room_key: str) -> Optional[dict[str, Any]]:
        """Return the clerk observation for one exact room key."""
        key = str(room_key or "").strip()
        if not key:
            return None
        row = self.conn.execute(
            "SELECT * FROM quest_givers WHERE room_key = ?",
            (key,),
        ).fetchone()
        return dict(row) if row else None

    def get_quest_givers(self) -> list[dict[str, Any]]:
        """Return all observed quest givers in deterministic room order."""
        rows = self.conn.execute(
            "SELECT * FROM quest_givers ORDER BY LOWER(area), room_key"
        ).fetchall()
        return [dict(row) for row in rows]

    def mark_quest_giver_used(self, room_key: str) -> None:
        """Record a clerk interaction only after the caller has a confirmed response."""
        key = str(room_key or "").strip()
        if not key:
            return
        now = utc_now_iso()
        self.conn.execute(
            "UPDATE quest_givers SET last_used = ?, updated_at = ? WHERE room_key = ?",
            (now, now, key),
        )
        self.conn.commit()

    def get_quest_hub_rooms(self) -> list[dict[str, Any]]:
        """Return observed clerk rooms with any matching local room metadata."""
        rows = self.conn.execute(
            """
            SELECT qg.room_key, qg.mob_name, qg.area, qg.requested_phrase,
                   qg.last_used, r.vnum, r.title AS room_title
            FROM quest_givers qg
            LEFT JOIN rooms r ON r.room_key = qg.room_key
            ORDER BY LOWER(qg.area), COALESCE(r.vnum, 2147483647), qg.room_key
            """
        ).fetchall()
        return [dict(row) for row in rows]

    def get_all_help_topics_with_body(self) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            """
            SELECT * FROM help_topics
            WHERE body_plain IS NOT NULL AND TRIM(body_plain) != ''
            ORDER BY min_level ASC, primary_keyword ASC
            """
        ).fetchall()
        return [dict(r) for r in rows]

    def upsert_rating_scale(
        self,
        *,
        rating_word: str,
        numeric_rank: int,
        category: Optional[str] = None,
        is_known_order: bool = True,
    ) -> None:
        word = rating_word.strip()
        existing = self.conn.execute(
            "SELECT * FROM rating_scale WHERE LOWER(rating_word) = LOWER(?)",
            (word,),
        ).fetchone()
        cats: list[str] = []
        if existing:
            try:
                cats = list(json.loads(existing["categories_json"] or "[]"))
            except Exception:
                cats = []
            if category and category not in cats:
                cats.append(category)
            self.conn.execute(
                """
                UPDATE rating_scale
                SET numeric_rank = ?,
                    categories_json = ?,
                    occurrences = occurrences + 1,
                    is_known_order = MAX(is_known_order, ?),
                    updated_at = ?
                WHERE rating_word = ?
                """,
                (
                    int(numeric_rank),
                    json.dumps(cats),
                    1 if is_known_order else 0,
                    utc_now_iso(),
                    existing["rating_word"],
                ),
            )
        else:
            if category:
                cats.append(category)
            self.conn.execute(
                """
                INSERT INTO rating_scale (
                    rating_word, numeric_rank, categories_json, occurrences, is_known_order, updated_at
                ) VALUES (?, ?, ?, 1, ?, ?)
                """,
                (word, int(numeric_rank), json.dumps(cats), 1 if is_known_order else 0, utc_now_iso()),
            )
        self.conn.commit()

    def get_rating_scale(self) -> list[dict[str, Any]]:
        """Return the complete documented rating scale in deterministic rank order."""
        rows = self.conn.execute(
            "SELECT * FROM rating_scale ORDER BY numeric_rank ASC, rating_word ASC"
        ).fetchall()
        return [dict(row) for row in rows]

    def get_rating_rank(self, rating_word: Optional[str]) -> Optional[int]:
        if not rating_word:
            return None
        row = self.conn.execute(
            "SELECT numeric_rank FROM rating_scale WHERE LOWER(rating_word) = LOWER(?)",
            (rating_word.strip(),),
        ).fetchone()
        return int(row["numeric_rank"]) if row else None

    def upsert_riddle(
        self,
        *,
        text: str,
        normalized_text: str,
        answer: Optional[str] = None,
        source: Optional[str] = None,
        success_count_delta: int = 0,
        failed_answers: Optional[list[str]] = None,
        needs_review: Optional[bool] = None,
    ) -> dict[str, Any]:
        clean_text = text.strip()
        existing = self.get_riddle(clean_text, normalized_text)
        now = utc_now_iso()
        if existing:
            prev_failed = json.loads(existing.get("failed_answers_json") or "[]")
            merged_failed = list(prev_failed)
            if failed_answers:
                for fa in failed_answers:
                    low = fa.strip().lower()
                    if low and low not in [x.lower() for x in merged_failed]:
                        merged_failed.append(fa.strip())
            new_answer = answer if answer is not None else existing.get("answer")
            new_source = source if source is not None else existing.get("source")
            new_succ = int(existing.get("success_count") or 0) + int(success_count_delta)
            new_review = (
                (1 if needs_review else 0)
                if needs_review is not None
                else int(existing.get("needs_review") or 0)
            )
            self.conn.execute(
                """
                UPDATE riddle_bank
                SET answer = ?,
                    source = ?,
                    success_count = ?,
                    failed_answers_json = ?,
                    needs_review = ?,
                    updated_at = ?
                WHERE id = ?
                """,
                (
                    new_answer,
                    new_source,
                    new_succ,
                    json.dumps(merged_failed),
                    new_review,
                    now,
                    existing["id"],
                ),
            )
        else:
            self.conn.execute(
                """
                INSERT INTO riddle_bank (
                    text, normalized_text, answer, source, success_count,
                    failed_answers_json, needs_review, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    clean_text,
                    normalized_text,
                    answer,
                    source,
                    max(0, int(success_count_delta)),
                    json.dumps(failed_answers or []),
                    1 if needs_review else 0,
                    now,
                ),
            )
        self.conn.commit()
        return self.get_riddle(clean_text, normalized_text) or {}

    def get_riddle(self, text: str, normalized_text: Optional[str] = None) -> Optional[dict[str, Any]]:
        row = self.conn.execute(
            "SELECT * FROM riddle_bank WHERE text = ?", (text.strip(),)
        ).fetchone()
        if not row and normalized_text:
            row = self.conn.execute(
                "SELECT * FROM riddle_bank WHERE normalized_text = ?", (normalized_text,)
            ).fetchone()
        return dict(row) if row else None

    def get_riddles(self, needs_review: Optional[bool] = None) -> list[dict[str, Any]]:
        if needs_review is not None:
            rows = self.conn.execute(
                "SELECT * FROM riddle_bank WHERE needs_review = ? ORDER BY id ASC",
                (1 if needs_review else 0,),
            ).fetchall()
        else:
            rows = self.conn.execute("SELECT * FROM riddle_bank ORDER BY id ASC").fetchall()
        return [dict(r) for r in rows]

    def upsert_quest_catalog_entry(
        self,
        *,
        title: str,
        keyword: str,
        story_text: str,
        suggested_level: Optional[int],
        difficulty: Optional[str],
        quest_points_rating: Optional[str],
        mobiles_rating: Optional[str],
        puzzle_rating: Optional[str],
        puzzle_note: Optional[str],
        overall_rating: Optional[str],
        equipment_rating: Optional[str],
        equipment_note: Optional[str],
        raw_text: str,
        entry_type: str = "quest_guide",
        extra_labels: Optional[dict[str, Any]] = None,
        puzzle_type: str = "none",
        puzzle_solvable: bool = True,
        linked_areas: Optional[list[str]] = None,
        linked_rooms: Optional[list[dict[str, Any]]] = None,
        linked_mobs: Optional[list[str]] = None,
        needs_review: bool = False,
        review_reason: Optional[str] = None,
    ) -> None:
        now = utc_now_iso()
        self.conn.execute(
            """
            INSERT INTO quest_catalog (
                title, keyword, entry_type, story_text, suggested_level,
                difficulty, quest_points_rating, mobiles_rating, puzzle_rating,
                puzzle_note, overall_rating, equipment_rating, equipment_note,
                extra_labels_json, raw_text, puzzle_type, puzzle_solvable,
                linked_areas_json, linked_rooms_json, linked_mobs_json,
                needs_review, review_reason, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(keyword) DO UPDATE SET
                title = excluded.title,
                entry_type = excluded.entry_type,
                story_text = excluded.story_text,
                suggested_level = excluded.suggested_level,
                difficulty = excluded.difficulty,
                quest_points_rating = excluded.quest_points_rating,
                mobiles_rating = excluded.mobiles_rating,
                puzzle_rating = excluded.puzzle_rating,
                puzzle_note = excluded.puzzle_note,
                overall_rating = excluded.overall_rating,
                equipment_rating = excluded.equipment_rating,
                equipment_note = excluded.equipment_note,
                extra_labels_json = excluded.extra_labels_json,
                raw_text = excluded.raw_text,
                puzzle_type = excluded.puzzle_type,
                puzzle_solvable = excluded.puzzle_solvable,
                linked_areas_json = excluded.linked_areas_json,
                linked_rooms_json = excluded.linked_rooms_json,
                linked_mobs_json = excluded.linked_mobs_json,
                needs_review = excluded.needs_review,
                review_reason = excluded.review_reason,
                updated_at = excluded.updated_at
            """,
            (
                title.strip(),
                keyword.strip(),
                entry_type,
                story_text,
                suggested_level,
                difficulty,
                quest_points_rating,
                mobiles_rating,
                puzzle_rating,
                puzzle_note,
                overall_rating,
                equipment_rating,
                equipment_note,
                json.dumps(extra_labels or {}),
                raw_text,
                puzzle_type,
                1 if puzzle_solvable else 0,
                json.dumps(linked_areas or []),
                json.dumps(linked_rooms or []),
                json.dumps(linked_mobs or []),
                1 if needs_review else 0,
                review_reason,
                now,
                now,
            ),
        )
        self.conn.commit()

    def get_quest_catalog(self) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            """
            SELECT * FROM quest_catalog
            ORDER BY COALESCE(suggested_level, 9999) ASC, title ASC
            """
        ).fetchall()
        return [dict(r) for r in rows]

    def update_quest_catalog_links(
        self,
        keyword: str,
        *,
        linked_areas: list[str],
        linked_rooms: list[dict[str, Any]],
        linked_mobs: list[str],
        needs_review: bool,
        review_reason: Optional[str],
    ) -> None:
        self.conn.execute(
            """
            UPDATE quest_catalog
            SET linked_areas_json = ?,
                linked_rooms_json = ?,
                linked_mobs_json = ?,
                needs_review = ?,
                review_reason = ?,
                updated_at = ?
            WHERE LOWER(keyword) = LOWER(?)
            """,
            (
                json.dumps(linked_areas),
                json.dumps(linked_rooms),
                json.dumps(linked_mobs),
                1 if needs_review else 0,
                review_reason,
                utc_now_iso(),
                keyword.strip(),
            ),
        )
        self.conn.commit()

    def get_quest_catalog_entry(self, keyword_or_title: str) -> Optional[dict[str, Any]]:
        q = keyword_or_title.strip()
        row = self.conn.execute(
            """
            SELECT * FROM quest_catalog
            WHERE LOWER(keyword) = LOWER(?) OR LOWER(title) = LOWER(?)
            LIMIT 1
            """,
            (q, q),
        ).fetchone()
        return dict(row) if row else None

    def get_quest_givers(self, area: Optional[str] = None) -> list[dict[str, Any]]:
        if area is not None:
            rows = self.conn.execute(
                "SELECT * FROM quest_givers WHERE LOWER(area) = LOWER(?) ORDER BY room_key ASC",
                (area.strip(),),
            ).fetchall()
        else:
            rows = self.conn.execute(
                "SELECT * FROM quest_givers ORDER BY area ASC, room_key ASC"
            ).fetchall()
        return [dict(r) for r in rows]

    def upsert_quest_giver(
        self,
        *,
        room_key: str,
        mob_name: str,
        area: str,
        trigger_text: str,
        requested_phrase: Optional[str] = None,
        last_used: Optional[str] = None,
    ) -> None:
        now = utc_now_iso()
        self.conn.execute(
            """
            INSERT INTO quest_givers (
                room_key, mob_name, area, trigger_text, requested_phrase, last_used, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(room_key) DO UPDATE SET
                mob_name = excluded.mob_name,
                area = excluded.area,
                trigger_text = excluded.trigger_text,
                requested_phrase = COALESCE(excluded.requested_phrase, quest_givers.requested_phrase),
                last_used = COALESCE(excluded.last_used, quest_givers.last_used),
                updated_at = excluded.updated_at
            """,
            (room_key, mob_name.strip(), area.strip(), trigger_text, requested_phrase, last_used, now),
        )
        self.conn.execute(
            "UPDATE rooms SET is_quest_hub = 1 WHERE room_key = ?",
            (room_key,),
        )
        self.conn.commit()

    def mark_room_quest_hub(self, room_key: str, is_hub: bool = True) -> None:
        self.conn.execute(
            "UPDATE rooms SET is_quest_hub = ? WHERE room_key = ?",
            (1 if is_hub else 0, room_key),
        )
        self.conn.commit()

    def get_quest_hub_rooms(self) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM rooms WHERE is_quest_hub = 1 AND dangerous = 0 ORDER BY vnum ASC"
        ).fetchall()
        return [dict(r) for r in rows]

    def get_quest_giver_by_room(self, room_key: str) -> Optional[dict[str, Any]]:
        row = self.conn.execute(
            "SELECT * FROM quest_givers WHERE room_key = ?", (room_key,)
        ).fetchone()
        return dict(row) if row else None

    def mark_quest_giver_used(self, room_key: str) -> None:
        now = utc_now_iso()
        self.conn.execute(
            "UPDATE quest_givers SET last_used = ?, updated_at = ? WHERE room_key = ?",
            (now, now, room_key),
        )
        self.conn.commit()

    def get_active_quests(self) -> list[dict[str, Any]]:
        """Return pending and in-progress quests for planner/status consumers."""
        rows = self.conn.execute(
            """
            SELECT * FROM quests
            WHERE LOWER(status) IN ('pending', 'in_progress')
            ORDER BY captured_at ASC, name ASC
            """
        ).fetchall()
        return [dict(r) for r in rows]

    def get_quest_samples(
        self,
        *,
        unmatched_only: bool = False,
        needs_review: Optional[bool] = None,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if unmatched_only:
            clauses.append("matched_pattern_id IS NULL")
        if needs_review is not None:
            clauses.append("needs_review = ?")
            params.append(1 if needs_review else 0)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = self.conn.execute(
            f"SELECT * FROM quest_samples {where} ORDER BY id ASC", tuple(params)
        ).fetchall()
        return [dict(r) for r in rows]

    def update_quest_sample_outcome(
        self,
        text: str,
        outcome: str,
        *,
        matched_pattern_id: Optional[int] = None,
        needs_review: Optional[bool] = None,
    ) -> None:
        now = utc_now_iso()
        fields: dict[str, Any] = {"outcome": outcome, "updated_at": now}
        if matched_pattern_id is not None:
            fields["matched_pattern_id"] = int(matched_pattern_id)
        if needs_review is not None:
            fields["needs_review"] = 1 if needs_review else 0
        cols = ", ".join(f"{k} = ?" for k in fields)
        vals = [*fields.values(), text.strip()]
        self.conn.execute(f"UPDATE quest_samples SET {cols} WHERE text = ?", vals)
        self.conn.commit()

    # ------------------------------------------------------------------
    # Performance Metrics & Regeneration Rooms (Efficiency Part 1)
    # ------------------------------------------------------------------
    def record_perf_metric(
        self,
        metric_type: str,
        duration_sec: float,
        *,
        area: Optional[str] = None,
        target: Optional[str] = None,
        command: Optional[str] = None,
        detail: Optional[dict[str, Any]] = None,
    ) -> int:
        state = self.get_character_state()
        char_name = str(state.get("char_name") or "").strip()
        char_key = char_name.lower() if char_name else "__unassigned__"
        class_name = str(state.get("class_name") or "").strip()
        class_key = class_name.lower() if class_name else "__unassigned__"
        columns = {
            row["name"]
            for row in self.conn.execute("PRAGMA table_info(perf_metrics)").fetchall()
        }
        if {"char_key", "class_key"}.issubset(columns):
            cur = self.conn.execute(
                """
                INSERT INTO perf_metrics (
                    ts, metric_type, duration_sec, area, target, command, detail_json, char_key, class_key
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    utc_now_iso(), metric_type.strip(), max(0.0, float(duration_sec)),
                    area, target, command, json.dumps(detail or {}), char_key, class_key,
                ),
            )
        else:
            cur = self.conn.execute(
                """
                INSERT INTO perf_metrics (
                    ts, metric_type, duration_sec, area, target, command, detail_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    utc_now_iso(), metric_type.strip(), max(0.0, float(duration_sec)),
                    area, target, command, json.dumps(detail or {}),
                ),
            )
        self.conn.commit()
        return int(cur.lastrowid)

    def get_perf_metrics(
        self, metric_type: Optional[str] = None, limit: Optional[int] = None
    ) -> list[dict[str, Any]]:
        state = self.get_character_state()
        char_name = str(state.get("char_name") or "").strip()
        class_name = str(state.get("class_name") or "").strip()
        char_key = char_name.lower() if char_name else "__unassigned__"
        class_key = class_name.lower() if class_name else "__unassigned__"
        clauses = ["char_key = ?", "class_key = ?"]
        params: list[Any] = [char_key, class_key]
        if metric_type is not None:
            clauses.append("LOWER(metric_type) = LOWER(?)")
            params.append(metric_type.strip())
        sql = "SELECT * FROM perf_metrics WHERE " + " AND ".join(clauses) + " ORDER BY id DESC"
        if limit is not None:
            sql += " LIMIT ?"
            params.append(int(limit))
        rows = self.conn.execute(sql, tuple(params)).fetchall()
        return [dict(r) for r in rows]

    def get_top_time_sinks(self, limit: int = 3) -> list[dict[str, Any]]:
        state = self.get_character_state()
        char_name = str(state.get("char_name") or "").strip()
        char_key = char_name.lower() if char_name else "__unassigned__"
        class_name = str(state.get("class_name") or "").strip()
        class_key = class_name.lower() if class_name else "__unassigned__"
        columns = {
            row["name"] for row in self.conn.execute("PRAGMA table_info(perf_metrics)").fetchall()
        }
        if not {"char_key", "class_key"}.issubset(columns):
            return []
        rows = self.conn.execute(
            """
            SELECT metric_type,
                   COUNT(*) AS events,
                   ROUND(SUM(duration_sec), 3) AS total_sec,
                   ROUND(AVG(duration_sec), 3) AS avg_sec,
                   ROUND(MAX(duration_sec), 3) AS max_sec
            FROM perf_metrics
            WHERE char_key = ? AND class_key = ?
            GROUP BY metric_type
            ORDER BY total_sec DESC, events DESC
            LIMIT ?
            """,
            (char_key, class_key, int(limit)),
        ).fetchall()
        return [dict(r) for r in rows]

    def upsert_regen_room(
        self,
        room_key: str,
        *,
        area: Optional[str] = None,
        room_title: Optional[str] = None,
        resource_type: str = "mana",
        regen_multiplier: float = 1.5,
        observed_hp_rate: float = 0.0,
        observed_res_rate: float = 0.0,
        source: str = "help",
        notes: Optional[str] = None,
    ) -> None:
        self.conn.execute(
            """
            INSERT INTO regen_rooms (
                room_key, area, room_title, resource_type, regen_multiplier,
                observed_hp_rate, observed_res_rate, source, notes, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(room_key) DO UPDATE SET
                area = COALESCE(excluded.area, regen_rooms.area),
                room_title = COALESCE(excluded.room_title, regen_rooms.room_title),
                resource_type = COALESCE(excluded.resource_type, regen_rooms.resource_type),
                regen_multiplier = MAX(regen_rooms.regen_multiplier, excluded.regen_multiplier),
                observed_hp_rate = CASE WHEN excluded.observed_hp_rate > 0 THEN excluded.observed_hp_rate ELSE regen_rooms.observed_hp_rate END,
                observed_res_rate = CASE WHEN excluded.observed_res_rate > 0 THEN excluded.observed_res_rate ELSE regen_rooms.observed_res_rate END,
                source = excluded.source,
                notes = COALESCE(excluded.notes, regen_rooms.notes),
                updated_at = excluded.updated_at
            """,
            (
                room_key,
                area,
                room_title,
                resource_type,
                float(regen_multiplier),
                float(observed_hp_rate),
                float(observed_res_rate),
                source,
                notes,
                utc_now_iso(),
            ),
        )
        self.conn.commit()

    def get_regen_rooms(self, resource_type: Optional[str] = None) -> list[dict[str, Any]]:
        if resource_type is not None:
            rt = resource_type.strip().lower()
            if rt == "m":
                rt = "mana"
            rows = self.conn.execute(
                """
                SELECT * FROM regen_rooms
                WHERE LOWER(resource_type) = ? OR LOWER(resource_type) = 'all'
                ORDER BY regen_multiplier DESC, observed_res_rate DESC
                """,
                (rt,),
            ).fetchall()
        else:
            rows = self.conn.execute(
                "SELECT * FROM regen_rooms ORDER BY regen_multiplier DESC, observed_res_rate DESC"
            ).fetchall()
        return [dict(r) for r in rows]

    # ------------------------------------------------------------------
    # Boss Fights, Danger Stats & Consumables helpers (Part 2)
    # ------------------------------------------------------------------
    def insert_boss_fight(
        self,
        *,
        mob_name: str,
        outcome: str,
        clock_ts: float = 0.0,
        room_key: Optional[str] = None,
        room_vnum: Optional[int] = None,
        area: Optional[str] = None,
        mob_level: Optional[int] = None,
        round_damages: Optional[list[int]] = None,
        max_burst: int = 0,
        avg_dpr: float = 0.0,
        special_attacks: Optional[list[str]] = None,
        rounds: int = 0,
        loot: Optional[list[str]] = None,
        consider_text: Optional[str] = None,
        player_level: Optional[int] = None,
        player_max_hp: Optional[int] = None,
        gear_score: Optional[float] = None,
        notes: Optional[str] = None,
    ) -> int:
        damages = [int(x) for x in (round_damages or [])]
        burst = max([int(max_burst), *(damages or [0])])
        dpr = float(avg_dpr) if avg_dpr > 0 else (sum(damages) / len(damages) if damages else 0.0)
        state = self.get_character_state()
        char_name = str(state.get("char_name") or "").strip()
        class_name = str(state.get("class_name") or "").strip()
        char_key = char_name.lower() if char_name else None
        class_key = class_name.lower() if class_name else None
        cur = self.conn.execute(
            """
            INSERT INTO boss_fights (
                ts, clock_ts, mob_name, room_key, room_vnum, area, mob_level,
                round_damages_json, max_burst, avg_dpr, special_attacks_json,
                rounds, outcome, loot_json, consider_text,
                player_level, player_max_hp, gear_score, notes, char_key, class_key
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                utc_now_iso(),
                float(clock_ts),
                mob_name,
                room_key,
                room_vnum,
                area,
                mob_level,
                json.dumps(damages),
                burst,
                round(dpr, 3),
                json.dumps(list(dict.fromkeys(special_attacks or []))),
                int(rounds),
                outcome,
                json.dumps(loot or []),
                consider_text,
                player_level,
                player_max_hp,
                gear_score,
                notes,
                char_key,
                class_key,
            ),
        )
        self.conn.commit()
        return int(cur.lastrowid)

    def get_boss_fights(
        self,
        mob_name: Optional[str] = None,
        limit: int = 100,
        *,
        include_other_characters: bool = False,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if mob_name:
            clauses.append("LOWER(mob_name) = LOWER(?)")
            params.append(mob_name)
        if not include_other_characters:
            state = self.get_character_state()
            char_name = str(state.get("char_name") or "").strip()
            class_name = str(state.get("class_name") or "").strip()
            if not char_name or not class_name:
                return []
            clauses.extend(["char_key = ?", "class_key = ?"])
            params.extend([char_name.lower(), class_name.lower()])
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(int(limit))
        rows = self.conn.execute(
            f"SELECT * FROM boss_fights {where} ORDER BY id DESC LIMIT ?",
            tuple(params),
        ).fetchall()
        return [dict(r) for r in rows]

    def get_latest_loss_for_mob(self, mob_name: str) -> Optional[dict[str, Any]]:
        state = self.get_character_state()
        char_name = str(state.get("char_name") or "").strip()
        class_name = str(state.get("class_name") or "").strip()
        if not char_name or not class_name:
            return None
        row = self.conn.execute(
            """
            SELECT * FROM boss_fights
            WHERE LOWER(mob_name) = LOWER(?)
              AND LOWER(outcome) IN ('death', 'fled', 'loss')
              AND char_key = ? AND class_key = ?
            ORDER BY id DESC LIMIT 1
            """,
            (
                mob_name,
                char_name.lower() if char_name else None,
                class_name.lower() if class_name else None,
            ),
        ).fetchone()
        return dict(row) if row else None

    def upsert_mob_danger_stats(
        self,
        *,
        mob_name: str,
        danger_score: float,
        max_burst: int,
        avg_dpr: float,
        special_attacks: Optional[list[str]] = None,
        deaths: int = 0,
        flees: int = 0,
        victories: int = 0,
        is_boss: bool = False,
        notes: Optional[str] = None,
        replace_counts: bool = False,
    ) -> None:
        if is_non_mob_entity(mob_name):
            return
        if replace_counts:
            self.conn.execute(
                """
                INSERT INTO mob_danger_stats (
                    mob_name, danger_score, max_burst, avg_dpr, special_attacks_json,
                    deaths, flees, victories, is_boss, notes, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(mob_name) DO UPDATE SET
                    danger_score = excluded.danger_score,
                    max_burst = excluded.max_burst,
                    avg_dpr = excluded.avg_dpr,
                    special_attacks_json = excluded.special_attacks_json,
                    deaths = excluded.deaths,
                    flees = excluded.flees,
                    victories = excluded.victories,
                    is_boss = excluded.is_boss,
                    notes = COALESCE(excluded.notes, mob_danger_stats.notes),
                    updated_at = excluded.updated_at
                """,
                (
                    mob_name,
                    round(float(danger_score), 3),
                    int(max_burst),
                    round(float(avg_dpr), 3),
                    json.dumps(list(dict.fromkeys(special_attacks or []))),
                    int(deaths),
                    int(flees),
                    int(victories),
                    1 if is_boss else 0,
                    notes,
                    utc_now_iso(),
                ),
            )
            self.conn.commit()
            return
        self.conn.execute(
            """
            INSERT INTO mob_danger_stats (
                mob_name, danger_score, max_burst, avg_dpr, special_attacks_json,
                deaths, flees, victories, is_boss, notes, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(mob_name) DO UPDATE SET
                danger_score = excluded.danger_score,
                max_burst = MAX(mob_danger_stats.max_burst, excluded.max_burst),
                avg_dpr = excluded.avg_dpr,
                special_attacks_json = excluded.special_attacks_json,
                deaths = MAX(mob_danger_stats.deaths, excluded.deaths),
                flees = MAX(mob_danger_stats.flees, excluded.flees),
                victories = MAX(mob_danger_stats.victories, excluded.victories),
                is_boss = MAX(mob_danger_stats.is_boss, excluded.is_boss),
                notes = COALESCE(excluded.notes, mob_danger_stats.notes),
                updated_at = excluded.updated_at
            """,
            (
                mob_name,
                round(float(danger_score), 3),
                int(max_burst),
                round(float(avg_dpr), 3),
                json.dumps(list(dict.fromkeys(special_attacks or []))),
                int(deaths),
                int(flees),
                int(victories),
                1 if is_boss else 0,
                notes,
                utc_now_iso(),
            ),
        )
        self.conn.commit()

    def get_mob_danger_stats(self, mob_name: str) -> Optional[dict[str, Any]]:
        row = self.conn.execute(
            "SELECT * FROM mob_danger_stats WHERE LOWER(mob_name) = LOWER(?)",
            (mob_name,),
        ).fetchone()
        return dict(row) if row else None

    def upsert_consumable(
        self,
        *,
        item_key: str,
        item_name: str,
        keyword: str,
        item_type: str,
        role: str,
        effects: Optional[list[str]] = None,
        count_delta: Optional[int] = None,
        count: Optional[int] = None,
        identified: bool = True,
        raw_text: Optional[str] = None,
        kind: Optional[str] = None,
        effect_text: Optional[str] = None,
        source_type: Optional[str] = None,
        source_name: Optional[str] = None,
        source_room_key: Optional[str] = None,
        price: Optional[int] = None,
        uses: Optional[int] = None,
        item_level: Optional[int] = None,
        order_only: Optional[bool] = None,
        needs_verification: Optional[bool] = None,
        use_verb: Optional[str] = None,
        requires_drop: Optional[bool] = None,
        last_verified: Optional[str] = None,
    ) -> None:
        now = utc_now_iso()
        existing = self.conn.execute(
            "SELECT count, identified FROM consumables WHERE item_key = ?",
            (item_key,),
        ).fetchone()
        if existing:
            cur_count = int(existing["count"])
            new_count = (
                max(0, int(count))
                if count is not None
                else max(0, cur_count + int(count_delta or 0))
            )
        else:
            new_count = max(0, int(count if count is not None else (count_delta if count_delta is not None else 1)))

        eff_kind = (kind or item_type).strip().lower()
        eff_text = effect_text if effect_text is not None else (", ".join(effects or []) if effects else None)
        eff_uses = int(uses) if uses is not None else 1
        eff_order = 1 if order_only else 0
        eff_nv = 1 if needs_verification else 0
        if needs_verification is not None:
            upd_nv: Optional[int] = 1 if needs_verification else 0
        elif existing and identified and int(existing["identified"] or 0) == 0:
            upd_nv = 0
        else:
            upd_nv = None
        eff_verb = use_verb.strip().lower() if use_verb else None
        eff_req_drop = 1 if requires_drop else 0

        self.conn.execute(
            """
            INSERT INTO consumables (
                item_key, item_name, keyword, item_type, role, effects_json,
                count, identified, raw_text, kind, effect_text,
                source_type, source_name, source_room_key, price, uses,
                item_level, order_only, needs_verification, use_verb, requires_drop,
                last_verified, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(item_key) DO UPDATE SET
                item_name = excluded.item_name,
                keyword = excluded.keyword,
                item_type = excluded.item_type,
                role = excluded.role,
                effects_json = excluded.effects_json,
                count = excluded.count,
                identified = MAX(consumables.identified, excluded.identified),
                raw_text = COALESCE(excluded.raw_text, consumables.raw_text),
                kind = COALESCE(excluded.kind, consumables.kind),
                effect_text = COALESCE(excluded.effect_text, consumables.effect_text),
                source_type = COALESCE(excluded.source_type, consumables.source_type),
                source_name = COALESCE(excluded.source_name, consumables.source_name),
                source_room_key = COALESCE(excluded.source_room_key, consumables.source_room_key),
                price = COALESCE(excluded.price, consumables.price),
                uses = COALESCE(?, consumables.uses),
                item_level = COALESCE(excluded.item_level, consumables.item_level),
                order_only = COALESCE(?, consumables.order_only),
                needs_verification = COALESCE(?, consumables.needs_verification),
                use_verb = COALESCE(?, consumables.use_verb),
                requires_drop = COALESCE(?, consumables.requires_drop),
                last_verified = COALESCE(excluded.last_verified, consumables.last_verified),
                updated_at = excluded.updated_at
            """,
            (
                item_key,
                item_name,
                keyword,
                item_type.lower(),
                role.lower(),
                json.dumps(effects or []),
                new_count,
                1 if identified else 0,
                raw_text,
                eff_kind,
                eff_text,
                source_type,
                source_name,
                source_room_key,
                price,
                eff_uses,
                item_level,
                eff_order,
                eff_nv,
                eff_verb,
                eff_req_drop,
                last_verified,
                now,
                uses,
                (1 if order_only else 0) if order_only is not None else None,
                upd_nv,
                eff_verb,
                (1 if requires_drop else 0) if requires_drop is not None else None,
            ),
        )
        self.conn.commit()

    def get_consumables(
        self, *, role: Optional[str] = None, identified_only: bool = True
    ) -> list[dict[str, Any]]:
        clauses = ["count > 0"]
        params: list[Any] = []
        if identified_only:
            clauses.append("identified = 1")
        if role:
            clauses.append("LOWER(role) = LOWER(?)")
            params.append(role)
        where_sql = " WHERE " + " AND ".join(clauses)
        rows = self.conn.execute(
            f"SELECT * FROM consumables{where_sql} ORDER BY count DESC, item_name ASC",
            tuple(params),
        ).fetchall()
        return [dict(r) for r in rows]

    def decrement_consumable(self, item_key: str, amount: int = 1) -> int:
        row = self.conn.execute(
            "SELECT count FROM consumables WHERE item_key = ?", (item_key,)
        ).fetchone()
        if not row:
            return 0
        new_count = max(0, int(row["count"]) - int(amount))
        self.conn.execute(
            "UPDATE consumables SET count = ?, updated_at = ? WHERE item_key = ?",
            (new_count, utc_now_iso(), item_key),
        )
        self.conn.commit()
        return new_count

    # ------------------------------------------------------------------
    # Gear Wishlist, Item Origin & Level XP Curve (Part 3)
    # ------------------------------------------------------------------
    def record_item_origin(
        self,
        item_key: str,
        *,
        origin_mob: Optional[str] = None,
        origin_room_key: Optional[str] = None,
    ) -> None:
        self.conn.execute(
            """
            UPDATE items
            SET origin_mob = COALESCE(?, origin_mob),
                origin_room_key = COALESCE(?, origin_room_key),
                last_seen = ?
            WHERE item_key = ?
            """,
            (origin_mob, origin_room_key, utc_now_iso(), item_key),
        )
        self.conn.commit()

    def replace_gear_wishlist(self, entries: list[dict[str, Any]]) -> None:
        self.conn.execute("DELETE FROM gear_wishlist")
        now = utc_now_iso()
        for rank, entry in enumerate(entries, start=1):
            self.conn.execute(
                """
                INSERT INTO gear_wishlist (
                    item_name, item_key, slot, equipped_score, candidate_score,
                    upgrade_value, source_type, source_name, area, difficulty,
                    drop_chance, room_key, priority_rank, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    entry["item_name"],
                    entry.get("item_key"),
                    entry["slot"],
                    float(entry.get("equipped_score", 0.0)),
                    float(entry.get("candidate_score", 0.0)),
                    float(entry.get("upgrade_value", 0.0)),
                    entry["source_type"],
                    entry.get("source_name"),
                    entry.get("area"),
                    entry.get("difficulty"),
                    entry.get("drop_chance"),
                    entry.get("room_key"),
                    rank,
                    now,
                ),
            )
        self.conn.commit()

    def get_gear_wishlist(self, limit: int = 50) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM gear_wishlist ORDER BY priority_rank ASC, upgrade_value DESC LIMIT ?",
            (int(limit),),
        ).fetchall()
        return [dict(r) for r in rows]

    def upsert_level_xp_curve(
        self,
        *,
        level: int,
        xp_needed: int,
        xp_cur_seen: Optional[int] = None,
        xp_gained_total: Optional[int] = None,
        observed_xp_per_hour: Optional[float] = None,
        est_time_to_level_sec: Optional[float] = None,
        best_zone: Optional[str] = None,
        is_bottleneck: Optional[bool] = None,
        notes: Optional[str] = None,
    ) -> None:
        existing = self.conn.execute(
            "SELECT * FROM level_xp_curve WHERE level = ?", (int(level),)
        ).fetchone()
        ex_dict = dict(existing) if existing else {}
        gained = (
            int(xp_gained_total)
            if xp_gained_total is not None
            else int(ex_dict.get("xp_gained_total") or 0)
        )
        obs_xphr = (
            float(observed_xp_per_hour)
            if observed_xp_per_hour is not None
            else float(ex_dict.get("observed_xp_per_hour") or 0.0)
        )
        bottleneck_val = (
            (1 if is_bottleneck else 0)
            if is_bottleneck is not None
            else int(ex_dict.get("is_bottleneck") or 0)
        )
        self.conn.execute(
            """
            INSERT INTO level_xp_curve (
                level, xp_needed, xp_cur_seen, xp_gained_total, observed_xp_per_hour,
                est_time_to_level_sec, best_zone, is_bottleneck, notes, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(level) DO UPDATE SET
                xp_needed = MAX(level_xp_curve.xp_needed, excluded.xp_needed),
                xp_cur_seen = COALESCE(excluded.xp_cur_seen, level_xp_curve.xp_cur_seen),
                xp_gained_total = excluded.xp_gained_total,
                observed_xp_per_hour = CASE
                    WHEN excluded.observed_xp_per_hour > 0 THEN excluded.observed_xp_per_hour
                    ELSE level_xp_curve.observed_xp_per_hour
                END,
                est_time_to_level_sec = COALESCE(excluded.est_time_to_level_sec, level_xp_curve.est_time_to_level_sec),
                best_zone = COALESCE(excluded.best_zone, level_xp_curve.best_zone),
                is_bottleneck = excluded.is_bottleneck,
                notes = COALESCE(excluded.notes, level_xp_curve.notes),
                updated_at = excluded.updated_at
            """,
            (
                int(level),
                int(xp_needed),
                xp_cur_seen,
                gained,
                round(obs_xphr, 2),
                round(float(est_time_to_level_sec), 2) if est_time_to_level_sec is not None else None,
                best_zone,
                bottleneck_val,
                notes,
                utc_now_iso(),
            ),
        )
        self.conn.commit()

    def get_level_xp_curve(self) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM level_xp_curve ORDER BY level ASC"
        ).fetchall()
        return [dict(r) for r in rows]

    # ------------------------------------------------------------------
    # Part 2: Blood Management Stats & Near-Buffer Incidents
    # ------------------------------------------------------------------
    def record_blood_stat(
        self,
        *,
        skill: str,
        mob: str,
        bp_gain: int,
        area: Optional[str] = None,
        room_key: Optional[str] = None,
        bp_before: Optional[int] = None,
        bp_after: Optional[int] = None,
        hp_gain: int = 0,
        duration_sec: float = 0.0,
        incident_flag: bool = False,
        notes: Optional[str] = None,
    ) -> int:
        cur = self.conn.execute(
            """
            INSERT INTO blood_stats (
                skill, mob, area, room_key, bp_before, bp_after, bp_gain,
                hp_gain, duration_sec, incident_flag, notes, time
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                skill.strip().lower(),
                mob.strip(),
                area,
                room_key,
                bp_before,
                bp_after,
                int(bp_gain),
                int(hp_gain),
                round(float(duration_sec), 3),
                1 if incident_flag else 0,
                notes,
                utc_now_iso(),
            ),
        )
        self.conn.commit()
        return int(cur.lastrowid)

    def get_blood_stats(self, limit: int = 200) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM blood_stats ORDER BY id DESC LIMIT ?",
            (int(limit),),
        ).fetchall()
        return [dict(r) for r in rows]

    def get_best_blood_sources(self, limit: int = 25) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            """
            SELECT skill,
                   mob,
                   COALESCE(area, 'Unknown Area') AS area,
                   COUNT(*) AS samples,
                   AVG(bp_gain) AS avg_bp_gain,
                   MAX(bp_gain) AS max_bp_gain,
                   AVG(hp_gain) AS avg_hp_gain,
                   AVG(duration_sec) AS avg_duration_sec
            FROM blood_stats
            GROUP BY skill, mob, COALESCE(area, 'Unknown Area')
            ORDER BY avg_bp_gain DESC, samples DESC
            LIMIT ?
            """,
            (int(limit),),
        ).fetchall()
        return [dict(r) for r in rows]

    def get_blood_near_buffer_incidents(self, limit: int = 50) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            """
            SELECT * FROM blood_stats
            WHERE incident_flag = 1
            ORDER BY id DESC LIMIT ?
            """,
            (int(limit),),
        ).fetchall()
        return [dict(r) for r in rows]

    # ------------------------------------------------------------------
    # Part 3: Supplies & Scroll Int-Requirement Helpers
    # ------------------------------------------------------------------
    def get_all_consumables(
        self, *, include_empty: bool = True, role: Optional[str] = None
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if not include_empty:
            clauses.append("count > 0")
        if role:
            clauses.append("LOWER(role) = LOWER(?)")
            params.append(role)
        where_sql = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        rows = self.conn.execute(
            f"SELECT * FROM consumables{where_sql} ORDER BY needs_verification ASC, count DESC, item_name ASC",
            tuple(params),
        ).fetchall()
        return [dict(r) for r in rows]

    def record_scroll_requirement(
        self,
        *,
        item_key: str,
        item_name: str,
        character_name: str,
        min_int_seen: Optional[int],
        result: str,
        raw_text: Optional[str] = None,
    ) -> None:
        self.conn.execute(
            """
            INSERT INTO scroll_requirements (
                item_key, item_name, character_name, min_int_seen, result, raw_text, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(item_key, character_name) DO UPDATE SET
                item_name = excluded.item_name,
                min_int_seen = COALESCE(excluded.min_int_seen, scroll_requirements.min_int_seen),
                result = excluded.result,
                raw_text = COALESCE(excluded.raw_text, scroll_requirements.raw_text),
                updated_at = excluded.updated_at
            """,
            (
                item_key.strip().lower(),
                item_name.strip(),
                character_name.strip(),
                int(min_int_seen) if min_int_seen is not None else None,
                result.strip().lower(),
                raw_text,
                utc_now_iso(),
            ),
        )
        self.conn.commit()

    def get_scroll_requirement(
        self, item_key: str, character_name: str
    ) -> Optional[dict[str, Any]]:
        row = self.conn.execute(
            """
            SELECT * FROM scroll_requirements
            WHERE LOWER(item_key) = LOWER(?) AND LOWER(character_name) = LOWER(?)
            """,
            (item_key.strip(), character_name.strip()),
        ).fetchone()
        return dict(row) if row else None

    def get_scroll_requirements(
        self, character_name: Optional[str] = None
    ) -> list[dict[str, Any]]:
        if character_name:
            rows = self.conn.execute(
                "SELECT * FROM scroll_requirements WHERE LOWER(character_name) = LOWER(?) ORDER BY item_name ASC",
                (character_name.strip(),),
            ).fetchall()
        else:
            rows = self.conn.execute(
                "SELECT * FROM scroll_requirements ORDER BY character_name ASC, item_name ASC"
            ).fetchall()
        return [dict(r) for r in rows]

    # ------------------------------------------------------------------
    # Bootstrap, Starter Guide, Starter Weapons & Identify Queue
    # ------------------------------------------------------------------
    def get_item_stats_count(self) -> int:
        row = self.conn.execute("SELECT COUNT(*) AS c FROM item_stats").fetchone()
        return int(row["c"]) if row else 0

    def upsert_starter_guide(
        self, source: str, raw_text: str, facts: Optional[dict[str, Any]] = None
    ) -> None:
        self.conn.execute(
            """
            INSERT INTO starter_guide (source, raw_text, facts_json, captured_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(source) DO UPDATE SET
                raw_text = excluded.raw_text,
                facts_json = excluded.facts_json,
                captured_at = excluded.captured_at
            """,
            (source.strip().lower(), raw_text, json.dumps(facts or {}), utc_now_iso()),
        )
        self.conn.commit()

    def get_starter_guide(self, source: Optional[str] = None) -> list[dict[str, Any]]:
        if source:
            rows = self.conn.execute(
                "SELECT * FROM starter_guide WHERE LOWER(source) = LOWER(?)",
                (source.strip(),),
            ).fetchall()
        else:
            rows = self.conn.execute(
                "SELECT * FROM starter_guide ORDER BY source ASC"
            ).fetchall()
        return [dict(r) for r in rows]

    def record_starter_weapon(
        self,
        *,
        class_name: str,
        weapon_name: str,
        reply_text: str,
        char_name: Optional[str] = None,
        weapon_type: Optional[str] = None,
        weapon_skill: Optional[str] = None,
    ) -> int:
        cur = self.conn.execute(
            """
            INSERT INTO starter_weapons (
                char_name, class_name, weapon_name, weapon_type, weapon_skill, reply_text, captured_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                char_name,
                class_name.strip(),
                weapon_name.strip(),
                weapon_type,
                weapon_skill,
                reply_text,
                utc_now_iso(),
            ),
        )
        self.conn.commit()
        return int(cur.lastrowid)

    def get_starter_weapons(
        self, class_name: Optional[str] = None
    ) -> list[dict[str, Any]]:
        if class_name:
            rows = self.conn.execute(
                "SELECT * FROM starter_weapons WHERE LOWER(class_name) = LOWER(?) ORDER BY id DESC",
                (class_name.strip(),),
            ).fetchall()
        else:
            rows = self.conn.execute(
                "SELECT * FROM starter_weapons ORDER BY id DESC"
            ).fetchall()
        return [dict(r) for r in rows]

    def enqueue_identify_item(
        self,
        item_key: str,
        item_name: str,
        keyword: str,
        source: Optional[str] = None,
    ) -> None:
        self.conn.execute(
            """
            INSERT INTO identify_queue (
                item_key, item_name, keyword, source, status, attempts, queued_at, identified_at
            ) VALUES (?, ?, ?, ?, 'pending', 0, ?, NULL)
            ON CONFLICT(item_key) DO UPDATE SET
                item_name = excluded.item_name,
                keyword = excluded.keyword,
                source = COALESCE(excluded.source, identify_queue.source)
            """,
            (item_key, item_name.strip(), keyword.strip().lower(), source, utc_now_iso()),
        )
        self.conn.commit()

    def get_pending_identify_queue(self, limit: int = 100) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM identify_queue WHERE status = 'pending' ORDER BY queued_at ASC LIMIT ?",
            (int(limit),),
        ).fetchall()
        return [dict(r) for r in rows]

    def increment_identify_queue_attempt(self, item_key: str) -> None:
        self.conn.execute(
            "UPDATE identify_queue SET attempts = attempts + 1 WHERE item_key = ?",
            (item_key,),
        )
        self.conn.commit()

    def mark_identify_queue_done(self, item_key: str, status: str = "done") -> None:
        self.conn.execute(
            "UPDATE identify_queue SET status = ?, identified_at = ? WHERE item_key = ?",
            (status, utc_now_iso(), item_key),
        )
        self.conn.commit()

    def upsert_bootstrap_step(
        self,
        step_name: str,
        status: str,
        reason: Optional[str] = None,
        reply_text: Optional[str] = None,
        detail: Optional[dict[str, Any]] = None,
    ) -> None:
        self.conn.execute(
            """
            INSERT INTO bootstrap_steps (step_name, status, reason, reply_text, detail_json, updated_at)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(step_name) DO UPDATE SET
                status = excluded.status,
                reason = COALESCE(excluded.reason, bootstrap_steps.reason),
                reply_text = COALESCE(excluded.reply_text, bootstrap_steps.reply_text),
                detail_json = excluded.detail_json,
                updated_at = excluded.updated_at
            """,
            (
                step_name.strip(),
                status.strip().lower(),
                reason,
                reply_text,
                json.dumps(detail or {}),
                utc_now_iso(),
            ),
        )
        self.conn.commit()

    def get_bootstrap_step(self, step_name: str) -> Optional[dict[str, Any]]:
        row = self.conn.execute(
            "SELECT * FROM bootstrap_steps WHERE step_name = ?",
            (step_name.strip(),),
        ).fetchone()
        return dict(row) if row else None

    def get_bootstrap_steps(self) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM bootstrap_steps ORDER BY updated_at ASC, step_name ASC"
        ).fetchall()
        return [dict(r) for r in rows]

    # ------------------------------------------------------------------
    # Hobgoblin Keep, Item Keep, Cooking, Respawns, Farm & Coverage
    # ------------------------------------------------------------------
    def add_keep_item(
        self,
        item_name: str,
        *,
        item_key: Optional[str] = None,
        reason: str = "key",
        keyword: Optional[str] = None,
    ) -> None:
        self.conn.execute(
            """
            INSERT INTO item_keep (item_name, item_key, reason, keyword, added_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(item_name) DO UPDATE SET
                item_key = COALESCE(excluded.item_key, item_keep.item_key),
                reason = excluded.reason,
                keyword = COALESCE(excluded.keyword, item_keep.keyword)
            """,
            (
                item_name.strip().lower(),
                item_key,
                reason.strip().lower(),
                keyword.strip().lower() if keyword else None,
                utc_now_iso(),
            ),
        )
        self.conn.commit()

    def is_item_kept(self, item_name: str) -> bool:
        if not item_name:
            return False
        low = item_name.strip().lower()
        row = self.conn.execute(
            "SELECT 1 FROM item_keep WHERE LOWER(item_name) = ? OR LOWER(keyword) = ? LIMIT 1",
            (low, low),
        ).fetchone()
        return row is not None

    def get_keep_items(self) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM item_keep ORDER BY item_name ASC"
        ).fetchall()
        return [dict(r) for r in rows]

    def verify_gear_source(
        self,
        source_name: str,
        item_name: str,
        *,
        source_type: Optional[str] = None,
        room_key: Optional[str] = None,
    ) -> None:
        """Record a gear source as verified only after an observed live drop."""
        source = str(source_name or "").strip()
        item = str(item_name or "").strip()
        if not source or not item:
            return
        kind = str(source_type or "mob_drop").strip() or "mob_drop"
        now = utc_now_iso()
        self.conn.execute(
            """
            INSERT INTO gear_sources (
                source_type, source_name, room_key, item_name, verified, updated_at
            ) VALUES (?, ?, ?, ?, 1, ?)
            ON CONFLICT(source_type, source_name, item_name) DO UPDATE SET
                verified = 1,
                room_key = COALESCE(excluded.room_key, gear_sources.room_key),
                updated_at = excluded.updated_at
            """,
            (kind, source, room_key, item, now),
        )
        self.conn.commit()

    def get_gear_sources(
        self,
        source_name: Optional[str] = None,
        *,
        verified_only: bool = False,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if source_name:
            clauses.append("LOWER(source_name) = LOWER(?)")
            params.append(source_name.strip())
        if verified_only:
            clauses.append("verified = 1")
        where_sql = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        rows = self.conn.execute(
            f"SELECT * FROM gear_sources{where_sql} ORDER BY source_name ASC, item_name ASC",
            tuple(params),
        ).fetchall()
        return [dict(r) for r in rows]

    def record_cooking_source(
        self,
        mob_name: str,
        body_part: str,
        *,
        area: Optional[str] = None,
        room_key: Optional[str] = None,
    ) -> None:
        self.conn.execute(
            """
            INSERT INTO cooking_sources (mob_name, body_part, area, room_key, count, last_seen)
            VALUES (?, ?, ?, ?, 1, ?)
            ON CONFLICT(mob_name, body_part) DO UPDATE SET
                area = COALESCE(excluded.area, cooking_sources.area),
                room_key = COALESCE(excluded.room_key, cooking_sources.room_key),
                count = cooking_sources.count + 1,
                last_seen = excluded.last_seen
            """,
            (mob_name.strip(), body_part.strip().lower(), area, room_key, utc_now_iso()),
        )
        self.conn.commit()

    def get_cooking_sources(self, mob_name: Optional[str] = None) -> list[dict[str, Any]]:
        if mob_name:
            rows = self.conn.execute(
                "SELECT * FROM cooking_sources WHERE LOWER(mob_name) = LOWER(?) ORDER BY count DESC",
                (mob_name.strip(),),
            ).fetchall()
        else:
            rows = self.conn.execute(
                "SELECT * FROM cooking_sources ORDER BY count DESC, mob_name ASC"
            ).fetchall()
        return [dict(r) for r in rows]

    def record_mob_kill_ts(
        self,
        mob_name: str,
        room_key: str,
        *,
        clock_ts: float,
        area: Optional[str] = None,
    ) -> None:
        now = utc_now_iso()
        self.conn.execute(
            """
            INSERT INTO mob_respawns (
                mob_name, room_key, area, last_killed_at, last_killed_iso, samples
            ) VALUES (?, ?, ?, ?, ?, 0)
            ON CONFLICT(mob_name, room_key) DO UPDATE SET
                area = COALESCE(excluded.area, mob_respawns.area),
                last_killed_at = excluded.last_killed_at,
                last_killed_iso = excluded.last_killed_iso
            """,
            (mob_name.strip(), room_key, area, float(clock_ts), now),
        )
        self.conn.commit()

    def record_mob_respawn_observed(
        self,
        mob_name: str,
        room_key: str,
        *,
        clock_ts: float,
        area: Optional[str] = None,
    ) -> Optional[float]:
        now = utc_now_iso()
        row = self.conn.execute(
            "SELECT * FROM mob_respawns WHERE LOWER(mob_name) = LOWER(?) AND room_key = ?",
            (mob_name.strip(), room_key),
        ).fetchone()
        if not row:
            self.conn.execute(
                """
                INSERT INTO mob_respawns (
                    mob_name, room_key, area, last_seen_at, last_seen_iso, samples
                ) VALUES (?, ?, ?, ?, ?, 0)
                """,
                (mob_name.strip(), room_key, area, float(clock_ts), now),
            )
            self.conn.commit()
            return None

        last_killed = row["last_killed_at"]
        last_seen = row["last_seen_at"]
        observed_sec: Optional[float] = None
        if last_killed is not None and (last_seen is None or float(last_killed) > float(last_seen)):
            delta = float(clock_ts) - float(last_killed)
            if delta > 0:
                observed_sec = round(delta, 2)

        if observed_sec is not None:
            n = int(row["samples"] or 0)
            prev_avg = float(row["avg_respawn_sec"] or 0.0)
            new_n = n + 1
            new_avg = round(((prev_avg * n) + observed_sec) / new_n, 2)
            prev_min = row["min_respawn_sec"]
            prev_max = row["max_respawn_sec"]
            new_min = observed_sec if prev_min is None else min(float(prev_min), observed_sec)
            new_max = observed_sec if prev_max is None else max(float(prev_max), observed_sec)
            self.conn.execute(
                """
                UPDATE mob_respawns
                SET area = COALESCE(?, area),
                    last_seen_at = ?,
                    last_seen_iso = ?,
                    avg_respawn_sec = ?,
                    min_respawn_sec = ?,
                    max_respawn_sec = ?,
                    samples = ?
                WHERE mob_name = ? AND room_key = ?
                """,
                (area, float(clock_ts), now, new_avg, new_min, new_max, new_n, row["mob_name"], room_key),
            )
        else:
            self.conn.execute(
                """
                UPDATE mob_respawns
                SET area = COALESCE(?, area),
                    last_seen_at = ?,
                    last_seen_iso = ?
                WHERE mob_name = ? AND room_key = ?
                """,
                (area, float(clock_ts), now, row["mob_name"], room_key),
            )
        self.conn.commit()
        return observed_sec

    def get_mob_respawns(self, mob_name: Optional[str] = None) -> list[dict[str, Any]]:
        if mob_name:
            rows = self.conn.execute(
                "SELECT * FROM mob_respawns WHERE LOWER(mob_name) = LOWER(?) ORDER BY last_seen_iso DESC",
                (mob_name.strip(),),
            ).fetchall()
        else:
            rows = self.conn.execute(
                "SELECT * FROM mob_respawns ORDER BY mob_name ASC"
            ).fetchall()
        return [dict(r) for r in rows]

    def get_ladder_gate(self, class_name: str, mob_name: str) -> Optional[dict[str, Any]]:
        row = self.conn.execute(
            """
            SELECT * FROM keep_ladder_gates
            WHERE LOWER(class_name) = LOWER(?) AND LOWER(mob_name) = LOWER(?)
            """,
            (class_name.strip(), mob_name.strip()),
        ).fetchone()
        return dict(row) if row else None

    def upsert_ladder_gate(
        self,
        *,
        class_name: str,
        mob_name: str,
        min_level: int,
        outcome: Optional[str] = None,
    ) -> None:
        existing = self.get_ladder_gate(class_name, mob_name)
        wins = int(existing["wins"]) if existing else 0
        losses = int(existing["losses"]) if existing else 0
        flees = int(existing["flees"]) if existing else 0
        if outcome == "victory":
            wins += 1
        elif outcome == "death":
            losses += 1
        elif outcome == "flee":
            flees += 1
        self.conn.execute(
            """
            INSERT INTO keep_ladder_gates (
                class_name, mob_name, min_level, wins, losses, flees, last_outcome, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(class_name, mob_name) DO UPDATE SET
                min_level = excluded.min_level,
                wins = excluded.wins,
                losses = excluded.losses,
                flees = excluded.flees,
                last_outcome = COALESCE(excluded.last_outcome, keep_ladder_gates.last_outcome),
                updated_at = excluded.updated_at
            """,
            (
                class_name.strip(),
                mob_name.strip(),
                int(min_level),
                wins,
                losses,
                flees,
                outcome,
                utc_now_iso(),
            ),
        )
        self.conn.commit()

    def insert_farm_stat(
        self,
        *,
        mob_name: str,
        char_class: Optional[str],
        char_level: Optional[int],
        kills: int,
        xp_gained: int,
        duration_sec: float,
        hp_lost: int,
        heals_used: int,
        outcome: str = "completed",
        stop_reason: Optional[str] = None,
        detail: Optional[dict[str, Any]] = None,
    ) -> int:
        xp_hr = round((float(xp_gained) / max(1.0, float(duration_sec))) * 3600.0, 2)
        state = self.get_character_state()
        char_key = str(state.get("char_name") or "").strip().lower() or None
        class_key = str(char_class or state.get("class_name") or "").strip().lower() or None
        farm_columns = {r["name"] for r in self.conn.execute("PRAGMA table_info(farm_stats)").fetchall()}
        if {"char_key", "class_key"}.issubset(farm_columns):
            cur = self.conn.execute(
                """
                INSERT INTO farm_stats (
                    ts, mob_name, char_class, char_level, kills, xp_gained,
                    duration_sec, xp_per_hour, hp_lost, heals_used, outcome, stop_reason, detail_json,
                    char_key, class_key
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    utc_now_iso(), mob_name.strip(), char_class, int(char_level) if char_level is not None else None,
                    int(kills), int(xp_gained), round(float(duration_sec), 2), xp_hr, int(hp_lost), int(heals_used),
                    outcome.strip().lower(), stop_reason, json.dumps(detail or {}), char_key, class_key,
                ),
            )
        else:
            cur = self.conn.execute(
                """
                INSERT INTO farm_stats (
                    ts, mob_name, char_class, char_level, kills, xp_gained,
                    duration_sec, xp_per_hour, hp_lost, heals_used, outcome, stop_reason, detail_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    utc_now_iso(), mob_name.strip(), char_class, int(char_level) if char_level is not None else None,
                    int(kills), int(xp_gained), round(float(duration_sec), 2), xp_hr, int(hp_lost), int(heals_used),
                    outcome.strip().lower(), stop_reason, json.dumps(detail or {}),
                ),
            )
        self.conn.commit()
        return int(cur.lastrowid)

    def get_farm_stats(
        self, mob_name: Optional[str] = None, limit: int = 50, *, include_other_characters: bool = False
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        columns = {r["name"] for r in self.conn.execute("PRAGMA table_info(farm_stats)").fetchall()}
        if not include_other_characters:
            state = self.get_character_state()
            char_key = str(state.get("char_name") or "").strip().lower()
            class_key = str(state.get("class_name") or "").strip().lower()
            if not char_key or not class_key or not {"char_key", "class_key"}.issubset(columns):
                return []
            clauses.extend(["char_key = ?", "class_key = ?"])
            params.extend([char_key, class_key])
        if mob_name:
            clauses.append("LOWER(mob_name) = LOWER(?)")
            params.append(mob_name.strip())
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(int(limit))
        rows = self.conn.execute(
            f"SELECT * FROM farm_stats {where} ORDER BY id DESC LIMIT ?", tuple(params)
        ).fetchall()
        return [dict(r) for r in rows]

    def flag_item_needs_review(
        self, item_key: str, reason: str, *, needs_review: bool = True
    ) -> None:
        self.conn.execute(
            """
            UPDATE items
            SET needs_review = ?, review_reason = ?, last_seen = ?
            WHERE item_key = ?
            """,
            (1 if needs_review else 0, reason, utc_now_iso(), item_key),
        )
        self.conn.commit()

    def get_items_needing_review(self) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM items WHERE needs_review = 1 ORDER BY last_seen DESC"
        ).fetchall()
        return [dict(r) for r in rows]

    def upsert_catalogue_coverage(
        self,
        *,
        bracket: str,
        area: str,
        mobs_known: int,
        mobs_with_drops_logged: int,
        mobs_3plus_kills: int,
        kills_logged: int,
        items_known: int,
        shops_known: int,
        shops_listed: int,
        phase: str,
    ) -> None:
        self.conn.execute(
            """
            INSERT INTO catalogue_coverage (
                bracket, area, mobs_known, mobs_with_drops_logged, mobs_3plus_kills,
                kills_logged, items_known, shops_known, shops_listed, phase, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(bracket, area) DO UPDATE SET
                mobs_known = excluded.mobs_known,
                mobs_with_drops_logged = excluded.mobs_with_drops_logged,
                mobs_3plus_kills = excluded.mobs_3plus_kills,
                kills_logged = excluded.kills_logged,
                items_known = excluded.items_known,
                shops_known = excluded.shops_known,
                shops_listed = excluded.shops_listed,
                phase = excluded.phase,
                updated_at = excluded.updated_at
            """,
            (
                bracket,
                area,
                int(mobs_known),
                int(mobs_with_drops_logged),
                int(mobs_3plus_kills),
                int(kills_logged),
                int(items_known),
                int(shops_known),
                int(shops_listed),
                phase,
                utc_now_iso(),
            ),
        )
        self.conn.commit()

    def get_catalogue_coverage(
        self, bracket: Optional[str] = None
    ) -> list[dict[str, Any]]:
        if bracket:
            rows = self.conn.execute(
                "SELECT * FROM catalogue_coverage WHERE bracket = ? ORDER BY kills_logged ASC, area ASC",
                (bracket,),
            ).fetchall()
        else:
            rows = self.conn.execute(
                "SELECT * FROM catalogue_coverage ORDER BY bracket ASC, kills_logged ASC, area ASC"
            ).fetchall()
        return [dict(r) for r in rows]

    # ------------------------------------------------------------------
    # Area Ladder, Roaming Aggro & Knat Survey Helpers
    # ------------------------------------------------------------------
    def upsert_area_ladder(
        self,
        area: str,
        min_level: int = 1,
        max_level: int = 100,
        *,
        hub: Optional[str] = None,
        source: str = "user_seed",
        verified: bool = False,
        route_hint: Optional[str] = None,
        notes: Optional[str] = None,
        est_xp_per_hour: float = 0.0,
    ) -> None:
        self.conn.execute(
            """
            INSERT INTO area_ladder (
                area, min_level, max_level, hub, source, verified,
                route_hint, notes, est_xp_per_hour, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(area) DO UPDATE SET
                min_level = excluded.min_level,
                max_level = excluded.max_level,
                hub = COALESCE(excluded.hub, area_ladder.hub),
                source = CASE
                    WHEN area_ladder.verified = 1 AND excluded.verified = 0 THEN area_ladder.source
                    ELSE excluded.source
                END,
                verified = MAX(area_ladder.verified, excluded.verified),
                route_hint = COALESCE(excluded.route_hint, area_ladder.route_hint),
                notes = COALESCE(excluded.notes, area_ladder.notes),
                est_xp_per_hour = CASE
                    WHEN excluded.est_xp_per_hour > 0 THEN excluded.est_xp_per_hour
                    ELSE area_ladder.est_xp_per_hour
                END,
                updated_at = excluded.updated_at
            """,
            (
                area.strip(),
                int(min_level),
                int(max_level),
                hub,
                source,
                1 if verified else 0,
                route_hint,
                notes,
                float(est_xp_per_hour),
                utc_now_iso(),
            ),
        )
        self.conn.commit()

    def get_area_ladder(self, area: Optional[str] = None) -> list[dict[str, Any]]:
        if area:
            rows = self.conn.execute(
                "SELECT * FROM area_ladder WHERE LOWER(area) = LOWER(?)",
                (area.strip(),),
            ).fetchall()
            if not rows:
                norm = self._normalize_area_lookup(area)
                if norm:
                    all_rows = self.conn.execute("SELECT * FROM area_ladder").fetchall()
                    rows = [
                        r for r in all_rows
                        if self._normalize_area_lookup(str(r["area"])) == norm
                    ]
        else:
            rows = self.conn.execute(
                "SELECT * FROM area_ladder ORDER BY min_level ASC, max_level ASC, area ASC"
            ).fetchall()
        return [dict(r) for r in rows]

    def upsert_roaming_aggro(
        self,
        mob_pattern: str,
        mob_name: Optional[str] = None,
        *,
        source: str = "observed",
        room_key: Optional[str] = None,
        area: Optional[str] = None,
        notes: Optional[str] = None,
        increment_incidents: bool = True,
    ) -> None:
        pat = mob_pattern.strip().lower()
        name_val = (mob_name or mob_pattern).strip()
        now = utc_now_iso()
        delta = 1 if increment_incidents else 0
        self.conn.execute(
            """
            INSERT INTO roaming_aggro (
                mob_pattern, mob_name, source, last_room_key, last_area, last_seen_at, incidents, notes, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(mob_pattern) DO UPDATE SET
                mob_name = COALESCE(NULLIF(excluded.mob_name, ''), roaming_aggro.mob_name),
                source = CASE
                    WHEN roaming_aggro.source = 'user_seed' AND excluded.source != 'user_seed' THEN roaming_aggro.source
                    ELSE excluded.source
                END,
                last_room_key = COALESCE(excluded.last_room_key, roaming_aggro.last_room_key),
                last_area = COALESCE(excluded.last_area, roaming_aggro.last_area),
                last_seen_at = excluded.last_seen_at,
                incidents = roaming_aggro.incidents + ?,
                notes = COALESCE(excluded.notes, roaming_aggro.notes),
                updated_at = excluded.updated_at
            """,
            (pat, name_val, source, room_key, area, now, 1 if increment_incidents else 0, notes, now, delta),
        )
        self.conn.commit()

    def get_roaming_aggro(self) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM roaming_aggro ORDER BY incidents DESC, mob_pattern ASC"
        ).fetchall()
        return [dict(r) for r in rows]

    def match_roaming_aggro(self, mob_name: str) -> Optional[dict[str, Any]]:
        low = mob_name.strip().lower()
        if not low:
            return None
        for row in self.get_roaming_aggro():
            pat = str(row["mob_pattern"]).strip().lower()
            if pat and (pat in low or low in pat):
                return row
        return None

    def upsert_knat_entity(
        self,
        *,
        entity_key: str,
        name: str,
        role: str,
        room_key: Optional[str] = None,
        room_vnum: Optional[int] = None,
        is_mobile: bool = False,
        details: Optional[dict[str, Any]] = None,
    ) -> None:
        self.conn.execute(
            """
            INSERT INTO knat_entities (
                entity_key, name, role, room_key, room_vnum, is_mobile, details_json, last_seen
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(entity_key) DO UPDATE SET
                name = excluded.name,
                role = excluded.role,
                room_key = COALESCE(excluded.room_key, knat_entities.room_key),
                room_vnum = COALESCE(excluded.room_vnum, knat_entities.room_vnum),
                is_mobile = MAX(knat_entities.is_mobile, excluded.is_mobile),
                details_json = excluded.details_json,
                last_seen = excluded.last_seen
            """,
            (
                entity_key.strip(),
                name.strip(),
                role.strip(),
                room_key,
                room_vnum,
                1 if is_mobile else 0,
                json.dumps(details or {}),
                utc_now_iso(),
            ),
        )
        self.conn.commit()

    def get_knat_entities(self, role: Optional[str] = None) -> list[dict[str, Any]]:
        if role:
            rows = self.conn.execute(
                "SELECT * FROM knat_entities WHERE LOWER(role) = LOWER(?) ORDER BY name ASC",
                (role.strip(),),
            ).fetchall()
        else:
            rows = self.conn.execute(
                "SELECT * FROM knat_entities ORDER BY role ASC, name ASC"
            ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            try:
                d["details"] = json.loads(d.get("details_json") or "{}")
            except json.JSONDecodeError:
                d["details"] = {}
            out.append(d)
        return out

    def record_knat_budget_entry(
        self,
        *,
        item_name: str,
        category: str,
        price: int,
        status: str,
        item_key: Optional[str] = None,
        currency: str = "gold",
        charisma_seen: Optional[int] = None,
        gold_before: Optional[int] = None,
        gold_after: Optional[int] = None,
        reason: Optional[str] = None,
    ) -> None:
        self.conn.execute(
            """
            INSERT INTO knat_budget_log (
                item_name, item_key, category, price, currency, charisma_seen,
                gold_before, gold_after, status, reason, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                item_name.strip(),
                item_key,
                category.strip(),
                int(price),
                currency,
                charisma_seen,
                gold_before,
                gold_after,
                status.strip(),
                reason,
                utc_now_iso(),
            ),
        )
        self.conn.commit()

    def get_knat_budget_logs(self, status: Optional[str] = None) -> list[dict[str, Any]]:
        if status:
            rows = self.conn.execute(
                "SELECT * FROM knat_budget_log WHERE status = ? ORDER BY id ASC",
                (status,),
            ).fetchall()
        else:
            rows = self.conn.execute(
                "SELECT * FROM knat_budget_log ORDER BY id ASC"
            ).fetchall()
        return [dict(r) for r in rows]

    def get_refused_purchase_count(self, item_name: str) -> int:
        row = self.conn.execute(
            "SELECT COUNT(*) AS c FROM knat_budget_log WHERE LOWER(item_name) = LOWER(?) AND status = 'refused'",
            (item_name.strip(),),
        ).fetchone()
        return int(row["c"]) if row else 0

    # ------------------------------------------------------------------
    # NPC Instructions, Lessons, Fix Rules, Supervisor Events
    # ------------------------------------------------------------------
    def upsert_npc_instruction(
        self,
        *,
        npc: str,
        text: str,
        phrase: str,
        context: str = "general",
        used: bool = False,
        outcome: Optional[str] = None,
    ) -> int:
        now = utc_now_iso()
        self.conn.execute(
            """
            INSERT INTO npc_instructions (
                npc, text, phrase, context, used, outcome, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(npc, phrase, context) DO UPDATE SET
                text = excluded.text,
                used = MAX(npc_instructions.used, excluded.used),
                outcome = COALESCE(excluded.outcome, npc_instructions.outcome),
                updated_at = excluded.updated_at
            """,
            (
                npc.strip() or "unknown",
                text.strip(),
                phrase.strip(),
                context.strip() or "general",
                1 if used else 0,
                outcome,
                now,
                now,
            ),
        )
        self.conn.commit()
        row = self.conn.execute(
            "SELECT id FROM npc_instructions WHERE npc = ? AND phrase = ? AND context = ?",
            (npc.strip() or "unknown", phrase.strip(), context.strip() or "general"),
        ).fetchone()
        return int(row["id"]) if row else 0

    def mark_npc_instruction_outcome(
        self,
        *,
        npc: str,
        phrase: str,
        context: str = "general",
        used: bool = True,
        outcome: str = "verified",
    ) -> None:
        self.conn.execute(
            """
            UPDATE npc_instructions
            SET used = ?, outcome = ?, updated_at = ?
            WHERE LOWER(npc) = LOWER(?) AND phrase = ? AND context = ?
            """,
            (1 if used else 0, outcome, utc_now_iso(), npc.strip(), phrase.strip(), context.strip()),
        )
        self.conn.commit()

    def get_npc_instructions(
        self,
        *,
        npc: Optional[str] = None,
        context: Optional[str] = None,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if npc:
            clauses.append("LOWER(npc) = LOWER(?)")
            params.append(npc.strip())
        if context:
            clauses.append("context = ?")
            params.append(context.strip())
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = self.conn.execute(
            f"SELECT * FROM npc_instructions {where} ORDER BY id DESC",
            tuple(params),
        ).fetchall()
        return [dict(r) for r in rows]

    def record_lesson_outcome(
        self,
        *,
        context_key: str,
        action: str,
        outcome: str,
        success: bool,
        adjustment: Optional[str] = None,
        expires: Optional[float] = None,
    ) -> dict[str, Any]:
        now_iso = utc_now_iso()
        existing = self.conn.execute(
            "SELECT * FROM lessons WHERE context_key = ? AND action = ?",
            (context_key, action),
        ).fetchone()
        if existing:
            succ = int(existing["success_count"] or 0) + (1 if success else 0)
            fail = int(existing["fail_count"] or 0) + (0 if success else 1)
            new_adj = adjustment if adjustment is not None else existing["adjustment"]
            new_exp = None if success else (expires if expires is not None else existing["expires"])
            self.conn.execute(
                """
                UPDATE lessons
                SET outcome = ?, success_count = ?, fail_count = ?,
                    last_seen = ?, adjustment = ?, expires = ?
                WHERE context_key = ? AND action = ?
                """,
                (outcome, succ, fail, now_iso, new_adj, new_exp, context_key, action),
            )
        else:
            succ = 1 if success else 0
            fail = 0 if success else 1
            self.conn.execute(
                """
                INSERT INTO lessons (
                    context_key, action, outcome, success_count, fail_count,
                    last_seen, adjustment, expires
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (context_key, action, outcome, succ, fail, now_iso, adjustment, expires),
            )
        self.conn.commit()
        row = self.conn.execute(
            "SELECT * FROM lessons WHERE context_key = ? AND action = ?",
            (context_key, action),
        ).fetchone()
        return dict(row) if row else {}

    def get_lesson(self, context_key: str, action: str) -> Optional[dict[str, Any]]:
        row = self.conn.execute(
            "SELECT * FROM lessons WHERE context_key = ? AND action = ?",
            (context_key, action),
        ).fetchone()
        return dict(row) if row else None

    def get_lessons_for_context(self, context_key: str) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM lessons WHERE context_key = ? ORDER BY success_count DESC, fail_count ASC",
            (context_key,),
        ).fetchall()
        return [dict(r) for r in rows]

    def get_recent_lessons(self, limit: int = 20) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM lessons ORDER BY last_seen DESC LIMIT ?",
            (int(limit),),
        ).fetchall()
        return [dict(r) for r in rows]

    def upsert_fix_rule(
        self,
        *,
        rule_id: str,
        trigger_pattern: str,
        fix_action: str,
        source: str = "learned",
        confidence: float = 0.5,
        active: bool = True,
    ) -> None:
        self.conn.execute(
            """
            INSERT INTO fix_rules (
                rule_id, trigger_pattern, fix_action, source, confidence,
                applied_count, success_count, fail_count, active, updated_at
            ) VALUES (?, ?, ?, ?, ?, 0, 0, 0, ?, ?)
            ON CONFLICT(rule_id) DO UPDATE SET
                trigger_pattern = excluded.trigger_pattern,
                fix_action = excluded.fix_action,
                source = CASE WHEN fix_rules.source = 'seeded' THEN 'seeded' ELSE excluded.source END,
                updated_at = excluded.updated_at
            """,
            (
                rule_id,
                trigger_pattern,
                fix_action,
                source,
                float(confidence),
                1 if active else 0,
                utc_now_iso(),
            ),
        )
        self.conn.commit()

    def get_fix_rules(self, active_only: bool = False) -> list[dict[str, Any]]:
        sql = "SELECT * FROM fix_rules"
        if active_only:
            sql += " WHERE active = 1"
        sql += " ORDER BY confidence DESC, success_count DESC, rule_id ASC"
        rows = self.conn.execute(sql).fetchall()
        return [dict(r) for r in rows]

    def record_fix_rule_outcome(
        self,
        rule_id: str,
        worked: bool,
        *,
        promote_successes: int = 2,
        demote_failures: int = 3,
    ) -> Optional[dict[str, Any]]:
        row = self.conn.execute(
            "SELECT * FROM fix_rules WHERE rule_id = ?",
            (rule_id,),
        ).fetchone()
        if not row:
            return None
        applied = int(row["applied_count"] or 0) + 1
        succ = int(row["success_count"] or 0) + (1 if worked else 0)
        fail = int(row["fail_count"] or 0) + (0 if worked else 1)
        conf = float(row["confidence"] or 0.5)
        active = int(row["active"] or 1)
        if worked:
            conf = min(1.0, max(conf, 0.5) + 0.15)
            if succ >= int(promote_successes):
                active = 1
                conf = max(conf, 0.8)
        else:
            conf = max(0.05, conf - 0.2)
            if fail >= int(demote_failures) and succ < fail:
                active = 0
        self.conn.execute(
            """
            UPDATE fix_rules
            SET applied_count = ?, success_count = ?, fail_count = ?,
                confidence = ?, active = ?, updated_at = ?
            WHERE rule_id = ?
            """,
            (applied, succ, fail, round(conf, 3), active, utc_now_iso(), rule_id),
        )
        self.conn.commit()
        updated = self.conn.execute(
            "SELECT * FROM fix_rules WHERE rule_id = ?",
            (rule_id,),
        ).fetchone()
        return dict(updated) if updated else None

    def record_supervisor_event(
        self,
        *,
        ts: float,
        mode: str,
        activity: str,
        ladder_level: int = 0,
        reason: Optional[str] = None,
        lesson: Optional[str] = None,
        fix_applied: Optional[str] = None,
    ) -> int:
        cur = self.conn.execute(
            """
            INSERT INTO supervisor_events (
                ts, ts_iso, mode, activity, ladder_level, reason, lesson, fix_applied
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                float(ts),
                utc_now_iso(),
                mode,
                activity,
                int(ladder_level),
                reason,
                lesson,
                fix_applied,
            ),
        )
        self.conn.commit()
        return int(cur.lastrowid)

    def get_supervisor_events(self, limit: int = 20) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM supervisor_events ORDER BY id DESC LIMIT ?",
            (int(limit),),
        ).fetchall()
        return [dict(r) for r in rows]

    # ------------------------------------------------------------------
    # Run Logging, Death Analysis & Tactical Overrides
    # ------------------------------------------------------------------
    def insert_run(
        self,
        *,
        run_type: str,
        target: Optional[str] = None,
        area: Optional[str] = None,
        char_name: Optional[str] = None,
        class_name: Optional[str] = None,
        start_level: Optional[int] = None,
        start_xp: Optional[int] = None,
        raw_log_start_id: Optional[int] = None,
        summary_json: Optional[dict[str, Any]] = None,
        started_at: Optional[str] = None,
    ) -> int:
        cur = self.conn.execute(
            """
            INSERT INTO runs (
                run_type, target, area, char_name, class_name,
                start_level, start_xp, raw_log_start_id, summary_json, started_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                run_type,
                target,
                area,
                char_name,
                class_name,
                start_level,
                start_xp,
                raw_log_start_id,
                json.dumps(summary_json or {}),
                started_at or utc_now_iso(),
            ),
        )
        self.conn.commit()
        return int(cur.lastrowid)

    def update_run(self, run_id: int, **fields: Any) -> None:
        if not fields:
            return
        allowed = {
            "target",
            "area",
            "end_level",
            "end_xp",
            "xp_gained",
            "gold_gained",
            "copper_gained",
            "kills",
            "deaths",
            "flees",
            "heals_cast",
            "consumables_used",
            "commands_sent",
            "command_failures",
            "command_failure_rate",
            "timeouts",
            "duration_sec",
            "xp_per_hour",
            "gold_per_hour",
            "copper_per_hour",
            "kills_per_hour",
            "raw_log_end_id",
            "outcome",
            "analyzed",
            "summary_json",
            "ended_at",
        }
        cols: list[str] = []
        vals: list[Any] = []
        for k, v in fields.items():
            if k not in allowed:
                continue
            if k == "summary_json" and isinstance(v, dict):
                v = json.dumps(v)
            cols.append(f"{k} = ?")
            vals.append(v)
        if not cols:
            return
        vals.append(int(run_id))
        self.conn.execute(
            f"UPDATE runs SET {', '.join(cols)} WHERE id = ?",
            tuple(vals),
        )
        self.conn.commit()

    def get_run(self, run_id: int) -> Optional[dict[str, Any]]:
        row = self.conn.execute("SELECT * FROM runs WHERE id = ?", (int(run_id),)).fetchone()
        return dict(row) if row else None

    def get_active_runs(self) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM runs WHERE outcome = 'running' OR analyzed = 0 ORDER BY id ASC"
        ).fetchall()
        return [dict(r) for r in rows]

    def get_recent_runs(self, limit: int = 20) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM runs ORDER BY id DESC LIMIT ?",
            (int(limit),),
        ).fetchall()
        return [dict(r) for r in rows]

    def insert_death_analysis(
        self,
        *,
        run_id: Optional[int] = None,
        ts: Optional[str] = None,
        char_name: Optional[str] = None,
        class_name: Optional[str] = None,
        level: Optional[int] = None,
        mob_name: Optional[str] = None,
        room_key: Optional[str] = None,
        room_vnum: Optional[int] = None,
        area: Optional[str] = None,
        hp_before: Optional[int] = None,
        hp_max: Optional[int] = None,
        expected_burst: Optional[int] = None,
        observed_burst: Optional[int] = None,
        bp_at_death: Optional[int] = None,
        primary_cause: str,
        evidence: Optional[dict[str, Any]] = None,
        recommendations: Optional[list[str]] = None,
        override_applied: Optional[str] = None,
    ) -> int:
        now = utc_now_iso()
        cur = self.conn.execute(
            """
            INSERT INTO death_analyses (
                run_id, ts, char_name, class_name, level, mob_name,
                room_key, room_vnum, area, hp_before, hp_max,
                expected_burst, observed_burst, bp_at_death,
                primary_cause, evidence_json, recommendations_json,
                override_applied, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                run_id,
                ts or now,
                char_name,
                class_name,
                level,
                mob_name,
                room_key,
                room_vnum,
                area,
                hp_before,
                hp_max,
                expected_burst,
                observed_burst,
                bp_at_death,
                primary_cause,
                json.dumps(evidence or {}),
                json.dumps(recommendations or []),
                override_applied,
                now,
            ),
        )
        self.conn.commit()
        return int(cur.lastrowid)

    def get_death_analyses(
        self, limit: int = 20, mob_name: Optional[str] = None
    ) -> list[dict[str, Any]]:
        if mob_name:
            rows = self.conn.execute(
                "SELECT * FROM death_analyses WHERE LOWER(mob_name) = LOWER(?) ORDER BY id DESC LIMIT ?",
                (mob_name.strip(), int(limit)),
            ).fetchall()
        else:
            rows = self.conn.execute(
                "SELECT * FROM death_analyses ORDER BY id DESC LIMIT ?",
                (int(limit),),
            ).fetchall()
        return [dict(r) for r in rows]

    def upsert_tactical_override(
        self,
        scope_key: str,
        *,
        heal_hp_pct: Optional[float] = None,
        flee_hp_pct: Optional[float] = None,
        pre_buff_required: Optional[bool] = None,
        require_full_hp_before_pull: Optional[bool] = None,
        notes: Optional[str] = None,
    ) -> None:
        key = scope_key.strip().lower()
        existing = self.get_tactical_override(key)
        eff_heal = heal_hp_pct
        eff_flee = flee_hp_pct
        eff_buff = (1 if pre_buff_required else 0) if pre_buff_required is not None else None
        eff_full = (1 if require_full_hp_before_pull else 0) if require_full_hp_before_pull is not None else None
        if existing:
            if eff_heal is not None and existing.get("heal_hp_pct") is not None:
                eff_heal = max(float(existing["heal_hp_pct"]), float(eff_heal))
            elif eff_heal is None:
                eff_heal = existing.get("heal_hp_pct")
            if eff_flee is not None and existing.get("flee_hp_pct") is not None:
                eff_flee = max(float(existing["flee_hp_pct"]), float(eff_flee))
            elif eff_flee is None:
                eff_flee = existing.get("flee_hp_pct")
            if eff_buff is None:
                eff_buff = existing.get("pre_buff_required")
            else:
                eff_buff = max(int(existing.get("pre_buff_required") or 0), eff_buff)
            if eff_full is None:
                eff_full = existing.get("require_full_hp_before_pull")
            else:
                eff_full = max(int(existing.get("require_full_hp_before_pull") or 0), eff_full)

        self.conn.execute(
            """
            INSERT INTO tactical_overrides (
                scope_key, heal_hp_pct, flee_hp_pct,
                pre_buff_required, require_full_hp_before_pull,
                notes, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(scope_key) DO UPDATE SET
                heal_hp_pct = excluded.heal_hp_pct,
                flee_hp_pct = excluded.flee_hp_pct,
                pre_buff_required = excluded.pre_buff_required,
                require_full_hp_before_pull = excluded.require_full_hp_before_pull,
                notes = COALESCE(excluded.notes, tactical_overrides.notes),
                updated_at = excluded.updated_at
            """,
            (
                key,
                round(float(eff_heal), 4) if eff_heal is not None else None,
                round(float(eff_flee), 4) if eff_flee is not None else None,
                eff_buff,
                eff_full,
                notes,
                utc_now_iso(),
            ),
        )
        self.conn.commit()

    def get_tactical_override(self, scope_key: str) -> Optional[dict[str, Any]]:
        row = self.conn.execute(
            "SELECT * FROM tactical_overrides WHERE LOWER(scope_key) = LOWER(?)",
            (scope_key.strip(),),
        ).fetchone()
        return dict(row) if row else None

    def get_all_tactical_overrides(self) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM tactical_overrides ORDER BY updated_at DESC, scope_key ASC"
        ).fetchall()
        return [dict(r) for r in rows]

    # ------------------------------------------------------------------
    # Self-Improving Engine Tables (`adaptive_params`, `strategy_experiments`, `process_lessons`)
    # ------------------------------------------------------------------
    def _seed_process_lessons(self) -> None:
        now = utc_now_iso()
        seeded = (
            (
                "prompt",
                "global",
                "mortal_prompt_tokens",
                "prompt_verified == 0 on mortal character",
                {
                    "action": "enable_r_and_verify_live_echo",
                    "prefer_tokens": ["%r", "%S", "%A", "%a", "%g", "%h", "%H", "%m", "%M", "%b", "%B", "%v", "%V", "%x", "%X", "%d", "%c"],
                    "verify_r_live": True,
                    "fallback_on_unresolved_r": True,
                },
                0.95,
                {"source": "live DoD prompt verification (%r works for mortals)"},
            ),
            (
                "alignment",
                "global",
                "alignment_bounds_and_zap_guard",
                "alignment shifts near class limits or item causes zap",
                {
                    "action": "enforce_alignment_range_and_flag_zap_items",
                    "range": [-1000, 1000],
                    "mark_item_needs_review": True,
                },
                0.95,
                {"source": "help alignment"},
            ),
            (
                "bootstrap",
                "global",
                "starter_hilorex_chest_gurg_sequence",
                "level <= 2 and no equipment after Hilorex say no",
                {
                    "action": "run_starter_bootstrap",
                    "steps": ["help start", "#1731 chest", "#1732 Gurg say I need a weapon", "recall 1 -- Hilorex"],
                },
                0.95,
                {"source": "help start & verified starter rooms"},
            ),
            (
                "supplies",
                "global",
                "nestor_identify_and_recall_books",
                "nestor shop verified or identify_capable == False",
                {
                    "action": "prefer_verified_nestor_books_and_check_list_help",
                    "books": ["identify", "recall"],
                    "require_live_verification": True,
                },
                0.90,
                {"source": "verified shop list & help"},
            ),
            (
                "hazard",
                "area:Hobgoblin Keep",
                "ankheg_hazard_gate",
                "char_level < ankheg_min_level near Yigos east exit",
                {
                    "action": "block_ankheg_room_and_forbid_random_flee",
                    "min_level": 25,
                    "hazard_mob": "Ankheg",
                },
                0.98,
                {"source": "help start Ankheg: 17 & verified room hazard"},
            ),
            (
                "survival",
                "class:bp_users",
                "bp_zero_fatal_guard",
                "class_name in (Vampire, Demon) and bp near safety buffer",
                {
                    "action": "refill_bp_early_and_enforce_cost_plus_buffer",
                    "fatal_at_zero": True,
                },
                0.98,
                {"source": "Vampire/Demon blood point mechanics"},
            ),
        )
        for domain, scope, lkey, trig, act_obj, conf, ev_obj in seeded:
            self.conn.execute(
                """
                INSERT INTO process_lessons (
                    domain, scope, lesson_key, trigger_condition, action_json,
                    confidence, wins, regressions, evidence_json, active, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, 0, 0, ?, 1, ?)
                ON CONFLICT(lesson_key) DO NOTHING
                """,
                (
                    domain,
                    scope,
                    lkey,
                    trig,
                    json.dumps(act_obj),
                    float(conf),
                    json.dumps(ev_obj),
                    now,
                ),
            )
            if lkey == "mortal_prompt_tokens":
                existing_prompt_lesson = self.conn.execute(
                    "SELECT action_json FROM process_lessons WHERE lesson_key = 'mortal_prompt_tokens'"
                ).fetchone()
                if existing_prompt_lesson and "omit_immortal_only" in (existing_prompt_lesson["action_json"] or ""):
                    self.conn.execute(
                        """
                        UPDATE process_lessons
                        SET trigger_condition = ?, action_json = ?, evidence_json = ?, updated_at = ?
                        WHERE lesson_key = 'mortal_prompt_tokens'
                        """,
                        (trig, json.dumps(act_obj), json.dumps(ev_obj), now),
                    )

    @staticmethod
    def _decode_adaptive_row(row: sqlite3.Row) -> dict[str, Any]:
        d = dict(row)
        try:
            gw = json.loads(d.get("gear_weights_json") or "{}")
            d["gear_weights"] = gw if isinstance(gw, dict) else {}
        except Exception:
            d["gear_weights"] = {}
        try:
            ex = json.loads(d.get("extra_json") or "{}")
            d["extra"] = ex if isinstance(ex, dict) else {}
        except Exception:
            d["extra"] = {}
        return d

    def get_adaptive_params(self, scope: str = "global") -> Optional[dict[str, Any]]:
        row = self.conn.execute(
            "SELECT * FROM adaptive_params WHERE LOWER(scope) = LOWER(?)",
            (scope.strip(),),
        ).fetchone()
        return self._decode_adaptive_row(row) if row else None

    def get_all_adaptive_params(self) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM adaptive_params ORDER BY CASE WHEN LOWER(scope)='global' THEN 0 ELSE 1 END, scope ASC"
        ).fetchall()
        return [self._decode_adaptive_row(r) for r in rows]

    def get_merged_adaptive_params(
        self,
        *,
        mob_name: Optional[str] = None,
        area: Optional[str] = None,
        class_name: Optional[str] = None,
    ) -> dict[str, Any]:
        merged: dict[str, Any] = {
            "scope": "global",
            "rest_hp_mult": 1.4,
            "heal_hp_pct": 0.55,
            "flee_hp_pct": 0.35,
            "preferred_style": None,
            "gear_weights": {},
            "extra": {},
            "matched_scopes": [],
        }
        scoped_global = self.get_character_class_scope_key("global")
        if scoped_global:
            candidates = [scoped_global]
            if class_name and str(class_name).strip():
                scoped = self.get_character_class_scope_key(f"class:{str(class_name).strip().lower()}")
                if scoped:
                    candidates.append(scoped)
            if area and str(area).strip():
                scoped = self.get_character_class_scope_key(f"area:{str(area).strip().lower()}")
                if scoped:
                    candidates.append(scoped)
            if mob_name and str(mob_name).strip():
                scoped = self.get_character_class_scope_key(f"mob:{str(mob_name).strip().lower()}")
                if scoped:
                    candidates.append(scoped)
        else:
            candidates = ["global"]
            if class_name and str(class_name).strip():
                candidates.append(f"class:{str(class_name).strip().lower()}")
            if area and str(area).strip():
                candidates.append(f"area:{str(area).strip().lower()}")
            if mob_name and str(mob_name).strip():
                candidates.append(f"mob:{str(mob_name).strip().lower()}")

        for sc in candidates:
            row = self.get_adaptive_params(sc)
            if not row:
                continue
            merged["matched_scopes"].append(row["scope"])
            merged["rest_hp_mult"] = float(row["rest_hp_mult"])
            merged["heal_hp_pct"] = float(row["heal_hp_pct"])
            merged["flee_hp_pct"] = float(row["flee_hp_pct"])
            if row.get("preferred_style") is not None:
                merged["preferred_style"] = row["preferred_style"]
            if row.get("gear_weights"):
                merged["gear_weights"] = {
                    **merged["gear_weights"],
                    **{k: float(v) for k, v in row["gear_weights"].items()},
                }
            if row.get("extra"):
                merged["extra"] = {**merged["extra"], **row["extra"]}
        return merged

    def upsert_adaptive_params(
        self,
        scope: str = "global",
        *,
        rest_hp_mult: Optional[float] = None,
        heal_hp_pct: Optional[float] = None,
        flee_hp_pct: Optional[float] = None,
        preferred_style: Any = ...,
        gear_weights: Optional[dict[str, float]] = None,
        replace_gear_weights: bool = False,
        extra: Optional[dict[str, Any]] = None,
        replace_extra: bool = False,
    ) -> dict[str, Any]:
        sc = scope.strip().lower()
        existing = self.get_adaptive_params(sc)
        eff_rest = float(
            rest_hp_mult
            if rest_hp_mult is not None
            else (existing["rest_hp_mult"] if existing else 1.4)
        )
        eff_heal = float(
            heal_hp_pct
            if heal_hp_pct is not None
            else (existing["heal_hp_pct"] if existing else 0.55)
        )
        eff_flee = float(
            flee_hp_pct
            if flee_hp_pct is not None
            else (existing["flee_hp_pct"] if existing else 0.35)
        )
        if preferred_style is ...:
            eff_style = existing["preferred_style"] if existing else None
        else:
            eff_style = preferred_style

        prev_gw = dict(existing["gear_weights"]) if existing else {}
        if gear_weights is None:
            eff_gw = prev_gw
        elif replace_gear_weights:
            eff_gw = {str(k): float(v) for k, v in gear_weights.items()}
        else:
            eff_gw = {**prev_gw, **{str(k): float(v) for k, v in gear_weights.items()}}

        prev_ex = dict(existing["extra"]) if existing else {}
        if extra is None:
            eff_ex = prev_ex
        elif replace_extra:
            eff_ex = dict(extra)
        else:
            eff_ex = {**prev_ex, **extra}

        now = utc_now_iso()
        self.conn.execute(
            """
            INSERT INTO adaptive_params (
                scope, rest_hp_mult, heal_hp_pct, flee_hp_pct,
                preferred_style, gear_weights_json, extra_json, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(scope) DO UPDATE SET
                rest_hp_mult = excluded.rest_hp_mult,
                heal_hp_pct = excluded.heal_hp_pct,
                flee_hp_pct = excluded.flee_hp_pct,
                preferred_style = excluded.preferred_style,
                gear_weights_json = excluded.gear_weights_json,
                extra_json = excluded.extra_json,
                updated_at = excluded.updated_at
            """,
            (
                sc,
                round(eff_rest, 4),
                round(eff_heal, 4),
                round(eff_flee, 4),
                eff_style,
                json.dumps(eff_gw),
                json.dumps(eff_ex),
                now,
            ),
        )
        self.conn.commit()
        return self.get_adaptive_params(sc) or {}

    def insert_strategy_experiment(
        self,
        *,
        domain: str,
        scope: str,
        hypothesis: str,
        param_key: str,
        old_value: Any,
        new_value: Any,
        baseline_metric: float,
        baseline_samples: int,
        target_samples: int = 5,
        status: str = "active",
    ) -> int:
        now = utc_now_iso()
        cur = self.conn.execute(
            """
            INSERT INTO strategy_experiments (
                domain, scope, hypothesis, param_key,
                old_value_json, new_value_json,
                baseline_metric, trial_metric,
                baseline_samples, trial_samples, target_samples,
                status, created_at, evaluated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, NULL, ?, 0, ?, ?, ?, NULL)
            """,
            (
                domain.strip(),
                scope.strip().lower(),
                hypothesis.strip(),
                param_key.strip(),
                json.dumps(old_value),
                json.dumps(new_value),
                float(baseline_metric),
                int(baseline_samples),
                max(1, int(target_samples)),
                status,
                now,
            ),
        )
        self.conn.commit()
        return int(cur.lastrowid)

    def get_active_experiment(
        self, domain: str, scope: str
    ) -> Optional[dict[str, Any]]:
        row = self.conn.execute(
            """
            SELECT * FROM strategy_experiments
            WHERE LOWER(domain) = LOWER(?) AND LOWER(scope) = LOWER(?) AND status = 'active'
            ORDER BY id DESC LIMIT 1
            """,
            (domain.strip(), scope.strip()),
        ).fetchone()
        return dict(row) if row else None

    def get_strategy_experiments(
        self,
        *,
        status: Optional[str] = None,
        domain: Optional[str] = None,
        limit: int = 30,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if status:
            clauses.append("status = ?")
            params.append(status.strip())
        if domain:
            clauses.append("LOWER(domain) = LOWER(?)")
            params.append(domain.strip())
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(int(limit))
        rows = self.conn.execute(
            f"SELECT * FROM strategy_experiments {where} ORDER BY id DESC LIMIT ?",
            tuple(params),
        ).fetchall()
        return [dict(r) for r in rows]

    def update_strategy_experiment(
        self, exp_id: int, **fields: Any
    ) -> None:
        allowed = {
            "trial_metric",
            "trial_samples",
            "status",
            "evaluated_at",
        }
        cols: list[str] = []
        vals: list[Any] = []
        for k, v in fields.items():
            if k in allowed:
                cols.append(f"{k} = ?")
                vals.append(v)
        if not cols:
            return
        vals.append(int(exp_id))
        self.conn.execute(
            f"UPDATE strategy_experiments SET {', '.join(cols)} WHERE id = ?",
            tuple(vals),
        )
        self.conn.commit()

    def upsert_process_lesson(
        self,
        *,
        domain: str,
        scope: str,
        lesson_key: str,
        trigger_condition: str,
        action: Any,
        confidence: Optional[float] = None,
        wins_delta: int = 0,
        regressions_delta: int = 0,
        evidence: Optional[dict[str, Any]] = None,
        active: Optional[bool] = None,
    ) -> dict[str, Any]:
        now = utc_now_iso()
        lkey = lesson_key.strip()
        existing = self.get_process_lesson_by_key(lkey)
        act_json = json.dumps(action) if not isinstance(action, str) else action
        ev_merged = dict(evidence or {})
        if existing:
            try:
                old_ev = json.loads(existing.get("evidence_json") or "{}")
                if isinstance(old_ev, dict):
                    ev_merged = {**old_ev, **ev_merged}
            except Exception:
                pass
            eff_wins = max(0, int(existing.get("wins") or 0) + int(wins_delta))
            eff_reg = max(0, int(existing.get("regressions") or 0) + int(regressions_delta))
            eff_conf = (
                float(confidence)
                if confidence is not None
                else float(existing.get("confidence") or 0.5)
            )
            eff_active = (1 if active else 0) if active is not None else int(existing.get("active", 1))
        else:
            eff_wins = max(0, int(wins_delta))
            eff_reg = max(0, int(regressions_delta))
            eff_conf = float(confidence if confidence is not None else 0.55)
            eff_active = (1 if active else 0) if active is not None else 1

        eff_conf = round(max(0.05, min(0.99, eff_conf)), 4)
        self.conn.execute(
            """
            INSERT INTO process_lessons (
                domain, scope, lesson_key, trigger_condition, action_json,
                confidence, wins, regressions, evidence_json, active, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(lesson_key) DO UPDATE SET
                domain = excluded.domain,
                scope = excluded.scope,
                trigger_condition = excluded.trigger_condition,
                action_json = excluded.action_json,
                confidence = excluded.confidence,
                wins = excluded.wins,
                regressions = excluded.regressions,
                evidence_json = excluded.evidence_json,
                active = excluded.active,
                updated_at = excluded.updated_at
            """,
            (
                domain.strip(),
                scope.strip().lower(),
                lkey,
                trigger_condition.strip(),
                act_json,
                eff_conf,
                eff_wins,
                eff_reg,
                json.dumps(ev_merged),
                eff_active,
                now,
            ),
        )
        self.conn.commit()
        return self.get_process_lesson_by_key(lkey) or {}

    def get_process_lesson_by_key(self, lesson_key: str) -> Optional[dict[str, Any]]:
        row = self.conn.execute(
            "SELECT * FROM process_lessons WHERE lesson_key = ?",
            (lesson_key.strip(),),
        ).fetchone()
        return dict(row) if row else None

    def get_process_lessons(
        self,
        *,
        domain: Optional[str] = None,
        active_only: bool = True,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if active_only:
            clauses.append("active = 1")
        if domain:
            clauses.append("LOWER(domain) = LOWER(?)")
            params.append(domain.strip())
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(int(limit))
        rows = self.conn.execute(
            f"SELECT * FROM process_lessons {where} ORDER BY confidence DESC, wins DESC, id ASC LIMIT ?",
            tuple(params),
        ).fetchall()
        return [dict(r) for r in rows]

    # ------------------------------------------------------------------
    # Mob Immunities & Resistances (permanent learned combat knowledge)
    # ------------------------------------------------------------------
    def record_mob_immunity(
        self,
        mob_name: str,
        damage_or_spell: str,
        *,
        effect_type: str = "immune",
        raw_line: Optional[str] = None,
    ) -> None:
        m_clean = re.sub(r"\s+", " ", mob_name.strip().lower())
        d_clean = re.sub(r"\s+", " ", damage_or_spell.strip().lower()).strip(".'\"!")
        if not m_clean or not d_clean:
            return
        now = utc_now_iso()
        self.conn.execute(
            """
            INSERT INTO mob_immunities (
                mob_name, damage_or_spell, effect_type, raw_line, hits, first_seen, last_seen
            ) VALUES (?, ?, ?, ?, 1, ?, ?)
            ON CONFLICT(mob_name, damage_or_spell) DO UPDATE SET
                effect_type = excluded.effect_type,
                raw_line = COALESCE(excluded.raw_line, mob_immunities.raw_line),
                hits = mob_immunities.hits + 1,
                last_seen = excluded.last_seen
            """,
            (m_clean, d_clean, effect_type.strip().lower(), raw_line, now, now),
        )
        self.conn.commit()

    def get_mob_immunities(self, mob_name: Optional[str] = None) -> list[dict[str, Any]]:
        if mob_name is not None and mob_name.strip():
            m_clean = re.sub(r"\s+", " ", mob_name.strip().lower())
            rows = self.conn.execute(
                "SELECT * FROM mob_immunities WHERE LOWER(mob_name) = LOWER(?) ORDER BY hits DESC, last_seen DESC",
                (m_clean,),
            ).fetchall()
            if not rows:
                # Try substring / keyword fallback (e.g., 'golem' vs 'an iron golem')
                all_rows = self.conn.execute("SELECT * FROM mob_immunities").fetchall()
                m_tokens = {
                    t for t in m_clean.split() if t not in {"a", "an", "the", "some"} and len(t) >= 3
                }
                matched: list[dict[str, Any]] = []
                for r in all_rows:
                    rm = str(r["mob_name"]).lower()
                    if rm == m_clean or (rm in m_clean) or (m_clean in rm):
                        matched.append(dict(r))
                    elif m_tokens and any(tok in rm.split() for tok in m_tokens):
                        matched.append(dict(r))
                return matched
            return [dict(r) for r in rows]
        rows = self.conn.execute(
            "SELECT * FROM mob_immunities ORDER BY mob_name ASC, damage_or_spell ASC"
        ).fetchall()
        return [dict(r) for r in rows]

    def is_mob_immune_to(
        self,
        mob_name: Optional[str],
        damage_or_spell: str,
        *,
        help_body: Optional[str] = None,
    ) -> Optional[dict[str, Any]]:
        if not mob_name or not mob_name.strip() or not damage_or_spell.strip():
            return None
        imm_rows = self.get_mob_immunities(mob_name)
        if not imm_rows:
            return None
        sk_low = damage_or_spell.strip().lower()
        h_low = (help_body or "").lower()
        element_aliases: dict[str, tuple[str, ...]] = {
            "fire": ("fire", "flame", "burn", "inferno", "heat", "hellfire", "fireshield"),
            "cold": ("cold", "frost", "ice", "chill", "freeze"),
            "lightning": ("lightning", "shock", "electric", "thunder", "bolt"),
            "acid": ("acid", "corrode", "dissolve"),
            "poison": ("poison", "venom", "toxic"),
            "energy": ("energy", "arcane", "magic"),
            "magic": ("magic", "spell", "arcane"),
            "psionic": ("psi", "psionic", "mind", "mental", "psychic"),
            "pierce": ("pierce", "piercing", "dagger", "backstab", "stab"),
            "slash": ("slash", "slashing", "cleave"),
            "bludgeon": ("bludgeon", "blunt", "bash", "crush", "smash"),
            "nonmagic": ("nonmagic", "non-magic", "mundane", "weapon"),
        }
        for row in imm_rows:
            imm = str(row["damage_or_spell"]).strip().lower()
            if not imm:
                continue
            if imm == sk_low or imm in sk_low or sk_low in imm:
                return row
            # Check elemental / damage-type mapping via spell name or help body
            for elem, keys in element_aliases.items():
                if imm == elem or any(k == imm or k in imm for k in keys):
                    if any(k in sk_low for k in keys) or (h_low and any(re.search(rf"\b{re.escape(k)}\b", h_low) for k in keys)):
                        return row
        return None

    # ------------------------------------------------------------------
    # Completionist Mastery Snapshots
    # ------------------------------------------------------------------
    def insert_mastery_snapshot(self, metrics: dict[str, Any]) -> int:
        cur = self.conn.execute(
            """
            INSERT INTO mastery_snapshots (
                ts, char_name, level, max_mortal_level, glory,
                areas_total, areas_reached, areas_explored_pct,
                rooms_total, rooms_frontier_clear, rooms_frontier_clear_pct,
                mobs_total, mobs_catalogued, mobs_catalogued_pct,
                items_total, items_catalogued, items_catalogued_pct,
                shops_total, shops_catalogued, shops_catalogued_pct,
                quests_solvable_total, quests_completed, quests_needs_review, quests_completed_pct,
                helps_commands_total, helps_commands_verified, helps_and_commands_pct,
                overall_mastery_pct, metrics_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                utc_now_iso(),
                metrics.get("char_name"),
                metrics.get("level"),
                int(metrics.get("max_mortal_level") or 100),
                int(metrics.get("glory") or 0),
                int(metrics.get("areas_total") or 0),
                int(metrics.get("areas_reached") or 0),
                float(metrics.get("areas_explored_pct") or 0.0),
                int(metrics.get("rooms_total") or 0),
                int(metrics.get("rooms_frontier_clear") or 0),
                float(metrics.get("rooms_frontier_clear_pct") or 0.0),
                int(metrics.get("mobs_total") or 0),
                int(metrics.get("mobs_catalogued") or 0),
                float(metrics.get("mobs_catalogued_pct") or 0.0),
                int(metrics.get("items_total") or 0),
                int(metrics.get("items_catalogued") or 0),
                float(metrics.get("items_catalogued_pct") or 0.0),
                int(metrics.get("shops_total") or 0),
                int(metrics.get("shops_catalogued") or 0),
                float(metrics.get("shops_catalogued_pct") or 0.0),
                int(metrics.get("quests_solvable_total") or 0),
                int(metrics.get("quests_completed") or 0),
                int(metrics.get("quests_needs_review") or 0),
                float(metrics.get("quests_completed_pct") or 0.0),
                int(metrics.get("helps_commands_total") or 0),
                int(metrics.get("helps_commands_verified") or 0),
                float(metrics.get("helps_and_commands_pct") or 0.0),
                float(metrics.get("overall_mastery_pct") or 0.0),
                json.dumps(metrics, sort_keys=True),
            ),
        )
        self.conn.commit()
        return int(cur.lastrowid)

    def get_latest_mastery_snapshot(self) -> Optional[dict[str, Any]]:
        row = self.conn.execute(
            "SELECT * FROM mastery_snapshots ORDER BY id DESC LIMIT 1"
        ).fetchone()
        return dict(row) if row else None

    def get_mastery_snapshots(self, limit: int = 20) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM mastery_snapshots ORDER BY id DESC LIMIT ?", (int(limit),)
        ).fetchall()
        return [dict(r) for r in rows]

    # ------------------------------------------------------------------
    # Phase 2A: Permanent Stratified Mob Encounters & Combat Intelligence
    # ------------------------------------------------------------------
    def _migrate_mob_encounters_columns(self) -> None:
        existing = {
            row["name"]
            for row in self.conn.execute("PRAGMA table_info(mob_encounters)").fetchall()
        }
        migrations = (
            ("encounter_uid", "TEXT"),
            ("mob_keywords_json", "TEXT NOT NULL DEFAULT '[]'"),
            ("is_partial_identity", "INTEGER NOT NULL DEFAULT 0"),
            ("observation_source", "TEXT NOT NULL DEFAULT 'live'"),
            ("player_level", "INTEGER"),
            ("player_max_hp", "INTEGER"),
            ("gear_score", "REAL"),
            ("weapon_type", "TEXT"),
            ("equipped_count", "INTEGER"),
            ("level_band", "TEXT NOT NULL DEFAULT 'unknown'"),
            ("gear_band", "TEXT NOT NULL DEFAULT 'unknown'"),
            ("duration_sec", "REAL"),
            ("rounds", "INTEGER"),
            ("xp_gained", "INTEGER"),
            ("damage_taken", "INTEGER"),
            ("max_burst", "INTEGER"),
            ("avg_dpr", "REAL"),
            ("round_damages_json", "TEXT"),
            ("clean_damage_taken", "INTEGER"),
            ("clean_max_burst", "INTEGER"),
            ("clean_avg_dpr", "REAL"),
            ("clean_round_damages_json", "TEXT"),
            ("clean_rounds_count", "INTEGER NOT NULL DEFAULT 0"),
            ("confounded_rounds_count", "INTEGER NOT NULL DEFAULT 0"),
            ("healing_observed", "INTEGER NOT NULL DEFAULT 0"),
            ("regen_observed", "INTEGER NOT NULL DEFAULT 0"),
            ("dot_damage_observed", "INTEGER NOT NULL DEFAULT 0"),
            ("multi_opponent_observed", "INTEGER NOT NULL DEFAULT 0"),
            ("measurement_confidence", "TEXT"),
            ("attribution_summary_json", "TEXT"),
            ("special_attacks_json", "TEXT NOT NULL DEFAULT '[]'"),
            ("mob_level", "INTEGER"),
            ("consider_text", "TEXT"),
            ("room_key", "TEXT"),
            ("room_vnum", "INTEGER"),
            ("area", "TEXT"),
            ("notes", "TEXT"),
        )
        for col, col_def in migrations:
            if col not in existing:
                self.conn.execute(f"ALTER TABLE mob_encounters ADD COLUMN {col} {col_def}")
        self.conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_mob_encounters_norm ON mob_encounters(norm_mob_name, utc_epoch)"
        )
        self.conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_mob_encounters_strata ON mob_encounters(norm_mob_name, level_band, gear_band, utc_epoch)"
        )
        self.conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_mob_encounters_uid ON mob_encounters(encounter_uid)"
        )

    def _migrate_legacy_combat_to_encounters(self) -> int:
        """One-time non-destructive backfill of legacy combat records into mob_encounters.

        Preserves unknown/unmeasured fields as NULL instead of keeping legacy 0 placeholders,
        and filters out pre-epoch monotonic clock_ts values cleanly.
        """
        if self.get_kv("legacy_mob_encounters_migrated_v1"):
            return 0
        now_epoch = time.time()
        inserted = 0
        seen_keys: set[tuple[str, str, str]] = set()

        try:
            boss_rows = self.conn.execute("SELECT * FROM boss_fights ORDER BY id ASC").fetchall()
        except sqlite3.Error:
            boss_rows = []
        for r in boss_rows:
            rd = dict(r)
            mob_name = str(rd.get("mob_name") or "").strip()
            if not mob_name:
                continue
            outcome = normalize_encounter_outcome(rd.get("outcome"))
            ts_str = str(rd.get("ts") or "")
            epoch = valid_utc_epoch(rd.get("clock_ts")) or parse_utc_iso_epoch(ts_str) or now_epoch
            iso_ts = ts_str if parse_utc_iso_epoch(ts_str) is not None else utc_iso_from_epoch(epoch)
            norm_mob, is_partial, kws = normalize_mob_identity(mob_name)
            dedup_k = (norm_mob, iso_ts[:19], outcome)
            seen_keys.add(dedup_k)
            rounds_val = int(rd["rounds"]) if rd.get("rounds") is not None and int(rd["rounds"]) > 0 else None
            raw_rdmg = rd.get("round_damages_json")
            try:
                rdmg_list = json.loads(raw_rdmg) if raw_rdmg else []
            except (TypeError, json.JSONDecodeError):
                rdmg_list = []
            has_dmg_telemetry = bool(rounds_val and (rdmg_list or int(rd.get("max_burst") or 0) > 0))
            dmg_taken = sum(int(x) for x in rdmg_list) if rdmg_list else None
            burst_val = int(rd["max_burst"]) if has_dmg_telemetry and rd.get("max_burst") is not None else None
            dpr_val = float(rd["avg_dpr"]) if has_dmg_telemetry and rd.get("avg_dpr") is not None else None
            self.record_mob_encounter(
                mob_name=mob_name,
                outcome=outcome,
                utc_epoch=epoch,
                ts=iso_ts,
                observation_source="legacy_migration",
                player_level=rd.get("player_level"),
                player_max_hp=rd.get("player_max_hp"),
                gear_score=rd.get("gear_score"),
                duration_sec=None,
                rounds=rounds_val,
                xp_gained=None,
                damage_taken=dmg_taken,
                max_burst=burst_val,
                avg_dpr=dpr_val,
                round_damages=rdmg_list if rdmg_list else None,
                special_attacks=json.loads(rd.get("special_attacks_json") or "[]")
                if rd.get("special_attacks_json")
                else None,
                mob_level=rd.get("mob_level"),
                consider_text=rd.get("consider_text"),
                room_key=rd.get("room_key"),
                room_vnum=rd.get("room_vnum"),
                area=rd.get("area"),
                notes=rd.get("notes"),
                is_partial_identity=is_partial,
                mob_keywords=kws,
                attribute_to_current_character=False,
                commit=False,
            )
            inserted += 1

        try:
            clog_rows = self.conn.execute("SELECT * FROM combat_logs ORDER BY id ASC").fetchall()
        except sqlite3.Error:
            clog_rows = []
        for r in clog_rows:
            rd = dict(r)
            mob_name = str(rd.get("mob_name") or "").strip()
            if not mob_name:
                continue
            outcome = normalize_encounter_outcome(rd.get("result"))
            ts_str = str(rd.get("ts") or "")
            epoch = parse_utc_iso_epoch(ts_str) or now_epoch
            iso_ts = ts_str if parse_utc_iso_epoch(ts_str) is not None else utc_iso_from_epoch(epoch)
            norm_mob, is_partial, kws = normalize_mob_identity(mob_name)
            dedup_k = (norm_mob, iso_ts[:19], outcome)
            if dedup_k in seen_keys:
                continue
            seen_keys.add(dedup_k)
            rounds_val = int(rd["rounds"]) if rd.get("rounds") is not None and int(rd["rounds"]) > 0 else None
            ttk_val = (
                float(rd["time_to_kill_sec"])
                if rd.get("time_to_kill_sec") is not None and float(rd["time_to_kill_sec"]) > 0.0
                else None
            )
            xp_val = (
                int(rd["xp_gained"])
                if outcome == "victory" and rd.get("xp_gained") is not None and int(rd["xp_gained"]) > 0
                else None
            )
            dmg_val = int(rd["damage_taken"]) if rounds_val is not None and rd.get("damage_taken") is not None else None
            dpr_val = (
                round(float(dmg_val) / float(rounds_val), 3)
                if dmg_val is not None and rounds_val
                else None
            )
            self.record_mob_encounter(
                mob_name=mob_name,
                outcome=outcome,
                utc_epoch=epoch,
                ts=iso_ts,
                observation_source="legacy_migration",
                duration_sec=ttk_val,
                rounds=rounds_val,
                xp_gained=xp_val,
                damage_taken=dmg_val,
                max_burst=None,
                avg_dpr=dpr_val,
                room_key=rd.get("room_key"),
                room_vnum=rd.get("room_vnum"),
                area=rd.get("area"),
                notes=rd.get("notes"),
                is_partial_identity=is_partial,
                mob_keywords=kws,
                attribute_to_current_character=False,
                commit=False,
            )
            inserted += 1

        self.set_kv("legacy_mob_encounters_migrated_v1", {"count": inserted, "ts": utc_now_iso()})
        self.conn.commit()
        return inserted

    def get_gear_metrics(self) -> dict[str, Any]:
        """Return currently observable gear metrics without fabricating unknown gear as 0."""
        equipped = self.get_equipped_gear()
        st = self.get_character_state()
        weapon_type = self.get_kv("equipped_weapon_type")
        if weapon_type is not None:
            weapon_type = str(weapon_type).strip() or None
        if equipped:
            gear_score = round(sum(float(g.get("score") or 0.0) for g in equipped), 2)
            return {
                "gear_score": gear_score,
                "equipped_count": len(equipped),
                "weapon_type": weapon_type,
                "gear_band": compute_gear_band(gear_score),
            }
        # Confirmed zero gear only if equipment check recorded empty or armor is explicitly known
        armor_val = st.get("armor")
        if self.get_kv("equipment_inspected_empty") or armor_val is not None:
            return {
                "gear_score": 0.0,
                "equipped_count": 0,
                "weapon_type": weapon_type,
                "gear_band": compute_gear_band(0.0),
            }
        return {
            "gear_score": None,
            "equipped_count": None,
            "weapon_type": weapon_type,
            "gear_band": "unknown",
        }

    def record_mob_encounter(
        self,
        *,
        mob_name: str,
        outcome: str,
        utc_epoch: Optional[float] = None,
        ts: Optional[str] = None,
        observation_source: str = "live",
        player_level: Optional[int] = None,
        player_max_hp: Optional[int] = None,
        gear_score: Optional[float] = None,
        weapon_type: Optional[str] = None,
        equipped_count: Optional[int] = None,
        duration_sec: Optional[float] = None,
        rounds: Optional[int] = None,
        xp_gained: Optional[int] = None,
        damage_taken: Optional[int] = None,
        max_burst: Optional[int] = None,
        avg_dpr: Optional[float] = None,
        round_damages: Optional[list[int]] = None,
        special_attacks: Optional[list[str]] = None,
        mob_level: Optional[int] = None,
        consider_text: Optional[str] = None,
        room_key: Optional[str] = None,
        room_vnum: Optional[int] = None,
        area: Optional[str] = None,
        notes: Optional[str] = None,
        is_partial_identity: Optional[bool] = None,
        mob_keywords: Optional[list[str]] = None,
        encounter_uid: Optional[str] = None,
        clean_damage_taken: Optional[int] = None,
        clean_max_burst: Optional[int] = None,
        clean_avg_dpr: Optional[float] = None,
        clean_round_damages: Optional[list[int]] = None,
        clean_rounds_count: int = 0,
        confounded_rounds_count: int = 0,
        healing_observed: bool = False,
        regen_observed: bool = False,
        dot_damage_observed: bool = False,
        multi_opponent_observed: bool = False,
        measurement_confidence: Optional[str] = None,
        attribution_summary: Optional[dict[str, Any]] = None,
        attribute_to_current_character: bool = True,
        commit: bool = True,
    ) -> int:
        state = self.get_character_state() if attribute_to_current_character else {}
        char_name = str(state.get("char_name") or "").strip()
        class_name = str(state.get("class_name") or "").strip()
        char_key = char_name.lower() if char_name else None
        class_key = class_name.lower() if class_name else None
        eff_epoch = valid_utc_epoch(utc_epoch)
        if eff_epoch is None:
            eff_epoch = parse_utc_iso_epoch(ts) or time.time()
        eff_ts = str(ts).strip() if isinstance(ts, str) and ts.strip() else utc_iso_from_epoch(eff_epoch)
        norm_name, auto_partial, auto_kws = normalize_mob_identity(mob_name)
        partial_flag = auto_partial if is_partial_identity is None else bool(is_partial_identity)
        kws = list(mob_keywords) if mob_keywords is not None else auto_kws
        canon_outcome = normalize_encounter_outcome(outcome)
        lvl_val = int(player_level) if (player_level is not None and int(player_level) > 0) else None
        hp_val = int(player_max_hp) if (player_max_hp is not None and int(player_max_hp) > 0) else None
        gs_val = round(float(gear_score), 2) if (gear_score is not None and math.isfinite(float(gear_score))) else None
        eq_cnt = int(equipped_count) if equipped_count is not None else None
        dur_val = round(float(duration_sec), 3) if (duration_sec is not None and float(duration_sec) > 0.0) else None
        rds_val = int(rounds) if (rounds is not None and int(rounds) > 0) else None
        xp_val = int(xp_gained) if xp_gained is not None else None
        dmg_val = int(damage_taken) if damage_taken is not None else None
        burst_val = int(max_burst) if max_burst is not None else None
        dpr_val = round(float(avg_dpr), 3) if avg_dpr is not None else None
        rdmg_json = json.dumps([int(x) for x in round_damages]) if round_damages is not None else None
        clean_dmg_val = int(clean_damage_taken) if clean_damage_taken is not None else None
        clean_burst_val = int(clean_max_burst) if clean_max_burst is not None else None
        clean_dpr_val = round(float(clean_avg_dpr), 3) if clean_avg_dpr is not None else None
        clean_rdmg_json = (
            json.dumps([int(x) for x in clean_round_damages])
            if clean_round_damages is not None
            else None
        )
        attr_json = json.dumps(attribution_summary, sort_keys=True) if attribution_summary is not None else None
        sp_json = json.dumps(list(dict.fromkeys(str(s) for s in (special_attacks or []) if s)))
        src = str(observation_source or "live").strip().lower() or "live"
        cur = self.conn.execute(
            """
            INSERT INTO mob_encounters (
                encounter_uid, ts, utc_epoch, mob_name, norm_mob_name, mob_keywords_json, is_partial_identity,
                outcome, observation_source, player_level, player_max_hp, gear_score,
                weapon_type, equipped_count, level_band, gear_band,
                duration_sec, rounds, xp_gained, damage_taken, max_burst, avg_dpr,
                round_damages_json,
                clean_damage_taken, clean_max_burst, clean_avg_dpr, clean_round_damages_json,
                clean_rounds_count, confounded_rounds_count,
                healing_observed, regen_observed, dot_damage_observed, multi_opponent_observed,
                measurement_confidence, attribution_summary_json,
                special_attacks_json, mob_level, consider_text,
                room_key, room_vnum, area, notes, char_key, class_key
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                encounter_uid,
                eff_ts,
                float(eff_epoch),
                mob_name.strip() or "unknown mob",
                norm_name,
                json.dumps(kws),
                1 if partial_flag else 0,
                canon_outcome,
                src,
                lvl_val,
                hp_val,
                gs_val,
                weapon_type,
                eq_cnt,
                compute_level_band(lvl_val),
                compute_gear_band(gs_val),
                dur_val,
                rds_val,
                xp_val,
                dmg_val,
                burst_val,
                dpr_val,
                rdmg_json,
                clean_dmg_val,
                clean_burst_val,
                clean_dpr_val,
                clean_rdmg_json,
                int(clean_rounds_count or 0),
                int(confounded_rounds_count or 0),
                1 if healing_observed else 0,
                1 if regen_observed else 0,
                1 if dot_damage_observed else 0,
                1 if multi_opponent_observed else 0,
                measurement_confidence,
                attr_json,
                sp_json,
                int(mob_level) if mob_level is not None else None,
                consider_text,
                room_key,
                int(room_vnum) if room_vnum is not None else None,
                area,
                notes,
                char_key,
                class_key,
            ),
        )
        if commit:
            self.conn.commit()
        return int(cur.lastrowid)

    def record_combat_round(
        self,
        *,
        encounter_id: Optional[int],
        encounter_uid: str,
        round_num: int,
        utc_epoch: Optional[float] = None,
        mob_name: Optional[str] = None,
        actor: Optional[str] = None,
        attribution_confidence: str = "certain",
        round_start_hp: Optional[int] = None,
        round_end_hp: Optional[int] = None,
        hp_max: Optional[int] = None,
        hp_delta: Optional[int] = None,
        round_start_res: Optional[int] = None,
        round_end_res: Optional[int] = None,
        res_type: Optional[str] = None,
        res_delta: Optional[int] = None,
        explicit_incoming_dmg: Optional[int] = None,
        explicit_outgoing_dmg: Optional[int] = None,
        explicit_healing: Optional[int] = None,
        explicit_regen: Optional[int] = None,
        explicit_dot_dmg: Optional[int] = None,
        clean_incoming_dmg: Optional[int] = None,
        confounded: bool = False,
        confound_reasons: Optional[list[str]] = None,
        event_counts: Optional[dict[str, int]] = None,
        opponents: Optional[list[str]] = None,
        duration_sec: Optional[float] = None,
        observation_source: str = "live",
        commit: bool = True,
    ) -> int:
        eff_epoch = valid_utc_epoch(utc_epoch) or time.time()
        norm_mob: Optional[str] = None
        if mob_name and str(mob_name).strip():
            norm_mob, _, _ = normalize_mob_identity(mob_name)
        cur = self.conn.execute(
            """
            INSERT INTO combat_rounds (
                encounter_id, encounter_uid, round_num, utc_epoch,
                mob_name, norm_mob_name, actor, attribution_confidence,
                round_start_hp, round_end_hp, hp_max, hp_delta,
                round_start_res, round_end_res, res_type, res_delta,
                explicit_incoming_dmg, explicit_outgoing_dmg, explicit_healing,
                explicit_regen, explicit_dot_dmg, clean_incoming_dmg,
                confounded, confound_reasons_json, event_counts_json, opponents_json,
                duration_sec, observation_source
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                int(encounter_id) if encounter_id is not None else None,
                str(encounter_uid),
                int(round_num),
                float(eff_epoch),
                mob_name.strip() if mob_name else None,
                norm_mob,
                actor.strip() if actor else None,
                str(attribution_confidence or "certain"),
                int(round_start_hp) if round_start_hp is not None else None,
                int(round_end_hp) if round_end_hp is not None else None,
                int(hp_max) if (hp_max is not None and int(hp_max) > 0) else None,
                int(hp_delta) if hp_delta is not None else None,
                int(round_start_res) if round_start_res is not None else None,
                int(round_end_res) if round_end_res is not None else None,
                res_type,
                int(res_delta) if res_delta is not None else None,
                int(explicit_incoming_dmg) if explicit_incoming_dmg is not None else None,
                int(explicit_outgoing_dmg) if explicit_outgoing_dmg is not None else None,
                int(explicit_healing) if explicit_healing is not None else None,
                int(explicit_regen) if explicit_regen is not None else None,
                int(explicit_dot_dmg) if explicit_dot_dmg is not None else None,
                int(clean_incoming_dmg) if clean_incoming_dmg is not None else None,
                1 if confounded else 0,
                json.dumps(list(confound_reasons or [])),
                json.dumps(dict(event_counts or {}), sort_keys=True),
                json.dumps(list(opponents or [])),
                round(float(duration_sec), 3) if duration_sec is not None else None,
                str(observation_source or "live").strip().lower() or "live",
            ),
        )
        if commit:
            self.conn.commit()
        return int(cur.lastrowid)

    def record_combat_round_event(
        self,
        *,
        encounter_id: Optional[int],
        encounter_uid: str,
        round_id: Optional[int] = None,
        round_num: Optional[int] = None,
        post_kill_window: bool = False,
        utc_epoch: Optional[float] = None,
        seq_in_fight: int = 0,
        category: str = "unknown",
        event_kind: str = "unknown",
        actor: Optional[str] = None,
        target: Optional[str] = None,
        attributed_mob: Optional[str] = None,
        attribution_confidence: str = "certain",
        attack: Optional[str] = None,
        verb: Optional[str] = None,
        severity_tier: Optional[int] = None,
        amount: Optional[int] = None,
        amount_known: bool = False,
        affect_name: Optional[str] = None,
        affect_polarity: Optional[str] = None,
        raw_ansi: str = "",
        plain_text: str = "",
        observation_source: str = "live",
        extra: Optional[dict[str, Any]] = None,
        commit: bool = True,
    ) -> int:
        eff_epoch = valid_utc_epoch(utc_epoch) or time.time()
        amt_val = int(amount) if (amount_known and amount is not None) else None
        cur = self.conn.execute(
            """
            INSERT INTO combat_round_events (
                encounter_id, encounter_uid, round_id, round_num, post_kill_window,
                utc_epoch, seq_in_fight, category, event_kind,
                actor, target, attributed_mob, attribution_confidence,
                attack, verb, severity_tier, amount, amount_known,
                affect_name, affect_polarity, raw_ansi, plain_text,
                observation_source, extra_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                int(encounter_id) if encounter_id is not None else None,
                str(encounter_uid),
                int(round_id) if round_id is not None else None,
                int(round_num) if round_num is not None else None,
                1 if post_kill_window else 0,
                float(eff_epoch),
                int(seq_in_fight),
                str(category or "unknown"),
                str(event_kind or "unknown"),
                str(actor).strip() if actor else None,
                str(target).strip() if target else None,
                str(attributed_mob).strip() if attributed_mob else None,
                str(attribution_confidence or "certain"),
                str(attack).strip() if attack else None,
                str(verb).strip() if verb else None,
                int(severity_tier) if severity_tier is not None else None,
                amt_val,
                1 if (amount_known and amt_val is not None) else 0,
                str(affect_name).strip() if affect_name else None,
                str(affect_polarity).strip() if affect_polarity else None,
                str(raw_ansi),
                str(plain_text),
                str(observation_source or "live").strip().lower() or "live",
                json.dumps(dict(extra or {}), sort_keys=True),
            ),
        )
        if commit:
            self.conn.commit()
        return int(cur.lastrowid)

    def get_combat_rounds(
        self,
        encounter_id: Optional[int] = None,
        *,
        encounter_uid: Optional[str] = None,
        mob_name: Optional[str] = None,
        include_confounded: bool = True,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if encounter_id is not None:
            clauses.append("encounter_id = ?")
            params.append(int(encounter_id))
        if encounter_uid is not None:
            clauses.append("encounter_uid = ?")
            params.append(str(encounter_uid))
        if mob_name is not None:
            norm_m, _, _ = normalize_mob_identity(mob_name)
            clauses.append("norm_mob_name = ?")
            params.append(norm_m)
        if not include_confounded:
            clauses.append("confounded = 0")
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = self.conn.execute(
            f"SELECT * FROM combat_rounds {where} ORDER BY id ASC", tuple(params)
        ).fetchall()
        return [dict(r) for r in rows]

    def get_combat_round_events(
        self,
        encounter_id: Optional[int] = None,
        *,
        encounter_uid: Optional[str] = None,
        category: Optional[str] = None,
        limit: Optional[int] = None,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if encounter_id is not None:
            clauses.append("encounter_id = ?")
            params.append(int(encounter_id))
        if encounter_uid is not None:
            clauses.append("encounter_uid = ?")
            params.append(str(encounter_uid))
        if category is not None:
            clauses.append("category = ?")
            params.append(str(category))
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"SELECT * FROM combat_round_events {where} ORDER BY id ASC"
        if limit is not None:
            sql += " LIMIT ?"
            params.append(int(limit))
        rows = self.conn.execute(sql, tuple(params)).fetchall()
        return [dict(r) for r in rows]

    def get_unknown_combat_round_events(
        self,
        encounter_id: Optional[int] = None,
        *,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        return self.get_combat_round_events(
            encounter_id=encounter_id,
            category="unknown",
            limit=limit,
        )

    def get_mob_encounters(
        self,
        mob_name: Optional[str] = None,
        *,
        norm_mob_name: Optional[str] = None,
        limit: Optional[int] = None,
        include_partial: bool = False,
        include_other_characters: bool = False,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        target_norm = norm_mob_name
        if target_norm is None and mob_name is not None:
            target_norm, _, _ = normalize_mob_identity(mob_name)
        if target_norm is not None:
            clauses.append("norm_mob_name = ?")
            params.append(target_norm)
        if not include_partial:
            clauses.append("is_partial_identity = 0")
        if not include_other_characters:
            state = self.get_character_state()
            char_name = str(state.get("char_name") or "").strip()
            class_name = str(state.get("class_name") or "").strip()
            if not char_name or not class_name:
                return []
            clauses.extend(["char_key = ?", "class_key = ?"])
            params.extend([char_name.lower(), class_name.lower()])
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"SELECT * FROM mob_encounters {where} ORDER BY utc_epoch DESC, id DESC"
        if limit is not None:
            sql += " LIMIT ?"
            params.append(int(limit))
        rows = self.conn.execute(sql, tuple(params)).fetchall()
        return [dict(r) for r in rows]

    @staticmethod
    def _aggregate_encounter_rows(
        rows: list[dict[str, Any]],
        *,
        now_utc: float,
        half_life_days: float = 3.0,
    ) -> dict[str, Any]:
        """Compute unweighted & recency-weighted statistics over a sequence newest-first."""
        counts = {"victory": 0, "flee": 0, "death": 0, "interrupted": 0, "unknown": 0}
        rw_counts = {"victory": 0.0, "flee": 0.0, "death": 0.0, "interrupted": 0.0, "unknown": 0.0}
        xp_vals: list[float] = []
        xp_weights: list[float] = []
        dur_vals: list[float] = []
        dur_weights: list[float] = []
        measured_rate_pairs: list[tuple[float, float, float]] = []  # (xp, dur_sec, weight)
        dmg_vals: list[float] = []
        dpr_vals: list[float] = []
        burst_entries: list[tuple[int, float, str]] = []
        specials: list[str] = []
        sources: dict[str, int] = {}
        clean_burst_sample_count = 0
        confounded_burst_sample_count = 0
        legacy_burst_sample_count = 0
        clean_rounds_total = 0
        confounded_rounds_total = 0

        half_life_sec = max(60.0, float(half_life_days) * 86400.0)
        for idx, r in enumerate(rows):
            out = normalize_encounter_outcome(r.get("outcome"))
            counts[out] = counts.get(out, 0) + 1
            comp_w = float(r.get("_comp_weight", 1.0))
            ep = valid_utc_epoch(r.get("utc_epoch")) or parse_utc_iso_epoch(r.get("ts")) or now_utc
            age_sec = max(0.0, float(now_utc) - ep)
            time_decay = max(0.05, 0.5 ** (age_sec / half_life_sec))
            rec_w = comp_w * (0.82 ** idx) * time_decay
            rw_counts[out] = rw_counts.get(out, 0.0) + rec_w

            src = str(r.get("observation_source") or "live").strip().lower()
            sources[src] = sources.get(src, 0) + 1

            if r.get("xp_gained") is not None:
                xp = float(r["xp_gained"])
                if xp >= 0.0:
                    xp_vals.append(xp)
                    xp_weights.append(rec_w)
            if r.get("duration_sec") is not None:
                dur = float(r["duration_sec"])
                if dur > 0.0:
                    dur_vals.append(dur)
                    dur_weights.append(rec_w)
            if (
                out == "victory"
                and r.get("xp_gained") is not None
                and float(r["xp_gained"]) >= 0.0
                and r.get("duration_sec") is not None
                and float(r["duration_sec"]) > 0.0
            ):
                measured_rate_pairs.append((float(r["xp_gained"]), float(r["duration_sec"]), rec_w))

            mc = r.get("measurement_confidence")
            if mc is not None and str(mc).strip() != "":
                mc_str = str(mc).strip().lower()
                clean_rds = int(r.get("clean_rounds_count") or 0)
                conf_rds = int(r.get("confounded_rounds_count") or 0)
                clean_rounds_total += clean_rds
                confounded_rounds_total += conf_rds
                if mc_str == "confounded":
                    if conf_rds > 0 or (r.get("rounds") is not None and int(r.get("rounds") or 0) > 0):
                        confounded_burst_sample_count += 1
                elif mc_str in ("clean", "partial"):
                    if r.get("clean_damage_taken") is not None:
                        dmg_vals.append(float(r["clean_damage_taken"]))
                    if r.get("clean_avg_dpr") is not None:
                        dpr_vals.append(float(r["clean_avg_dpr"]))
                    if r.get("clean_max_burst") is not None:
                        burst_entries.append((int(r["clean_max_burst"]), rec_w, out))
                        clean_burst_sample_count += 1
            else:
                if r.get("damage_taken") is not None:
                    dmg_vals.append(float(r["damage_taken"]))
                if r.get("avg_dpr") is not None:
                    dpr_vals.append(float(r["avg_dpr"]))
                if r.get("max_burst") is not None:
                    burst_entries.append((int(r["max_burst"]), rec_w, out))
                    legacy_burst_sample_count += 1

            try:
                sp_list = json.loads(r.get("special_attacks_json") or "[]")
                for sp in sp_list:
                    if sp and sp not in specials:
                        specials.append(sp)
            except (TypeError, json.JSONDecodeError):
                pass

        decisive = counts["victory"] + counts["flee"] + counts["death"]
        rw_decisive = rw_counts["victory"] + rw_counts["flee"] + rw_counts["death"]

        # Beta/Laplace smoothed probabilities (neutral-cautious prior avoiding 1-sample cliff edges)
        smoothed_win_rate = round((rw_counts["victory"] + 1.5) / (rw_decisive + 2.0), 4)
        smoothed_loss_rate = round((rw_counts["death"] + rw_counts["flee"] + 0.5) / (rw_decisive + 2.0), 4)
        smoothed_death_rate = round((rw_counts["death"] + 0.25) / (rw_decisive + 2.0), 4)
        smoothed_survival_prob = round(
            max(
                0.05,
                min(
                    0.99,
                    (rw_counts["victory"] + 2.0)
                    / (rw_counts["victory"] + rw_counts["flee"] + 1.5 * rw_counts["death"] + 2.2),
                ),
            ),
            4,
        )
        raw_win_rate = round(counts["victory"] / decisive, 4) if decisive > 0 else None
        rw_win_rate = round(rw_counts["victory"] / rw_decisive, 4) if rw_decisive > 1e-6 else None
        confidence = round(rw_decisive / (rw_decisive + 4.0), 4)

        avg_xp = round(sum(xp_vals) / len(xp_vals), 2) if xp_vals else None
        rw_xp = (
            round(sum(x * w for x, w in zip(xp_vals, xp_weights)) / sum(xp_weights), 2)
            if xp_vals and sum(xp_weights) > 0
            else avg_xp
        )
        avg_dur = round(sum(dur_vals) / len(dur_vals), 3) if dur_vals else None
        rw_dur = (
            round(sum(d * w for d, w in zip(dur_vals, dur_weights)) / sum(dur_weights), 3)
            if dur_vals and sum(dur_weights) > 0
            else avg_dur
        )
        measured_xp_per_min: Optional[float] = None
        if measured_rate_pairs:
            w_xp_sum = sum(x * w for x, _, w in measured_rate_pairs)
            w_min_sum = sum((d / 60.0) * w for _, d, w in measured_rate_pairs)
            if w_min_sum > 0:
                measured_xp_per_min = round(w_xp_sum / w_min_sum, 2)

        observed_max_burst: Optional[int] = (
            max(b for b, _, _ in burst_entries) if burst_entries else None
        )
        robust_burst: Optional[int] = None
        if burst_entries:
            sorted_b = sorted(b for b, _, _ in burst_entries)
            n_b = len(sorted_b)
            if n_b == 1:
                robust_burst = sorted_b[0]
            elif n_b == 2:
                robust_burst = sorted_b[-1]
            else:
                top_b = sorted_b[-1]
                second_b = sorted_b[-2]
                med_b = sorted_b[n_b // 2]
                newest_burst, _, newest_out = burst_entries[0]
                is_old_single_outlier = (
                    top_b > max(20, int(round(max(second_b, med_b) * 2.2)))
                    and not (newest_burst == top_b and newest_out in ("death", "flee"))
                )
                if is_old_single_outlier:
                    robust_burst = int(round(0.65 * second_b + 0.35 * med_b))
                else:
                    p85_idx = min(n_b - 1, max(0, int(math.floor(0.85 * (n_b - 1)))))
                    p85 = sorted_b[p85_idx]
                    rw_mean_b = sum(b * w for b, w, _ in burst_entries) / max(1e-6, sum(w for _, w, _ in burst_entries))
                    robust_burst = int(round(max(p85, rw_mean_b)))

        avg_dmg = round(sum(dmg_vals) / len(dmg_vals), 2) if dmg_vals else None
        avg_dpr = round(sum(dpr_vals) / len(dpr_vals), 2) if dpr_vals else None

        if clean_burst_sample_count > 0 and confounded_burst_sample_count == 0 and confounded_rounds_total == 0:
            burst_measurement_confidence = "clean"
        elif clean_burst_sample_count > 0:
            burst_measurement_confidence = "mixed"
        elif confounded_burst_sample_count > 0 and not burst_entries:
            burst_measurement_confidence = "confounded"
        elif legacy_burst_sample_count > 0:
            burst_measurement_confidence = "legacy"
        else:
            burst_measurement_confidence = "unmeasured"

        return {
            "encounters_total": len(rows),
            "decisive_count": decisive,
            "victories": counts["victory"],
            "flees": counts["flee"],
            "deaths": counts["death"],
            "interrupted": counts["interrupted"],
            "unknown": counts["unknown"],
            "recency_weighted_victories": round(rw_counts["victory"], 4),
            "recency_weighted_flees": round(rw_counts["flee"], 4),
            "recency_weighted_deaths": round(rw_counts["death"], 4),
            "effective_decisive_n": round(rw_decisive, 4),
            "raw_win_rate": raw_win_rate,
            "recency_weighted_win_rate": rw_win_rate,
            "smoothed_win_rate": smoothed_win_rate,
            "smoothed_loss_rate": smoothed_loss_rate,
            "smoothed_death_rate": smoothed_death_rate,
            "smoothed_survival_prob": smoothed_survival_prob,
            "confidence": confidence,
            "xp_measured_count": len(xp_vals),
            "duration_measured_count": len(dur_vals),
            "damage_measured_count": len(dmg_vals),
            "burst_measured_count": len(burst_entries),
            "clean_burst_sample_count": clean_burst_sample_count,
            "confounded_burst_sample_count": confounded_burst_sample_count,
            "legacy_burst_sample_count": legacy_burst_sample_count,
            "clean_rounds_total": clean_rounds_total,
            "confounded_rounds_total": confounded_rounds_total,
            "burst_measurement_confidence": burst_measurement_confidence,
            "avg_xp": avg_xp,
            "recency_weighted_xp": rw_xp,
            "avg_duration_sec": avg_dur,
            "recency_weighted_duration_sec": rw_dur,
            "measured_xp_per_min": measured_xp_per_min,
            "recent_xp_values": xp_vals[:6],
            "avg_damage_taken": avg_dmg,
            "avg_dpr": avg_dpr,
            "observed_max_burst": observed_max_burst,
            "robust_burst": robust_burst,
            "special_attacks": specials,
            "sources": sources,
        }

    def get_mob_combat_profile(
        self,
        mob_name: str,
        *,
        player_level: Optional[int] = None,
        gear_score: Optional[float] = None,
        now_utc: Optional[float] = None,
        half_life_days: float = 3.0,
    ) -> dict[str, Any]:
        """Build stratified lifetime + comparable/recency-weighted profile for a mob."""
        eff_now = valid_utc_epoch(now_utc) or time.time()
        norm_name, is_partial, _ = normalize_mob_identity(mob_name)
        if player_level is None:
            st = self.get_character_state()
            if st.get("level") is not None and int(st["level"]) > 0:
                player_level = int(st["level"])
        if gear_score is None:
            gm = self.get_gear_metrics()
            gear_score = gm.get("gear_score")

        all_rows = self.get_mob_encounters(norm_mob_name=norm_name, include_partial=is_partial)
        used_legacy_fallback = False

        if not all_rows:
            # Conservative fallback for pre-existing callers/tests that only seeded boss_fights / combat_logs
            bf_rows = self.get_boss_fights(mob_name, limit=50)
            cl_rows = self.get_combat_logs(mob_name=mob_name, limit=50)
            if bf_rows:
                used_legacy_fallback = True
                for bf in bf_rows:
                    ep = valid_utc_epoch(bf.get("clock_ts")) or parse_utc_iso_epoch(bf.get("ts")) or eff_now
                    rds = int(bf["rounds"]) if bf.get("rounds") is not None and int(bf["rounds"]) > 0 else None
                    try:
                        rdmg = json.loads(bf.get("round_damages_json") or "[]")
                    except (TypeError, json.JSONDecodeError):
                        rdmg = []
                    has_dmg = bool(rds and (rdmg or int(bf.get("max_burst") or 0) > 0))
                    all_rows.append(
                        {
                            "ts": bf.get("ts") or utc_iso_from_epoch(ep),
                            "utc_epoch": ep,
                            "mob_name": bf.get("mob_name") or mob_name,
                            "norm_mob_name": norm_name,
                            "outcome": normalize_encounter_outcome(bf.get("outcome")),
                            "observation_source": "legacy_boss_fights",
                            "player_level": bf.get("player_level"),
                            "player_max_hp": bf.get("player_max_hp"),
                            "gear_score": bf.get("gear_score"),
                            "duration_sec": None,
                            "rounds": rds,
                            "xp_gained": None,
                            "damage_taken": sum(int(x) for x in rdmg) if rdmg else None,
                            "max_burst": int(bf["max_burst"]) if has_dmg else None,
                            "avg_dpr": float(bf["avg_dpr"]) if has_dmg and bf.get("avg_dpr") is not None else None,
                            "special_attacks_json": bf.get("special_attacks_json") or "[]",
                        }
                    )
            elif cl_rows:
                used_legacy_fallback = True
                for cl in cl_rows:
                    crd = dict(cl)
                    ep = parse_utc_iso_epoch(crd.get("ts")) or eff_now
                    rds = int(crd["rounds"]) if crd.get("rounds") is not None and int(crd["rounds"]) > 0 else None
                    dur = (
                        float(crd["time_to_kill_sec"])
                        if crd.get("time_to_kill_sec") is not None and float(crd["time_to_kill_sec"]) > 0
                        else None
                    )
                    out = normalize_encounter_outcome(crd.get("result"))
                    xp = int(crd["xp_gained"]) if out == "victory" and int(crd.get("xp_gained") or 0) > 0 else None
                    dmg = int(crd["damage_taken"]) if rds is not None and crd.get("damage_taken") is not None else None
                    dpr = round(float(dmg) / float(rds), 3) if dmg is not None and rds else None
                    all_rows.append(
                        {
                            "ts": crd.get("ts") or utc_iso_from_epoch(ep),
                            "utc_epoch": ep,
                            "mob_name": crd.get("mob_name") or mob_name,
                            "norm_mob_name": norm_name,
                            "outcome": out,
                            "observation_source": "legacy_combat_logs",
                            "player_level": None,
                            "player_max_hp": None,
                            "gear_score": None,
                            "duration_sec": dur,
                            "rounds": rds,
                            "xp_gained": xp,
                            "damage_taken": dmg,
                            "max_burst": None,
                            "avg_dpr": dpr,
                            "special_attacks_json": "[]",
                        }
                    )

        comp_rows: list[dict[str, Any]] = []
        excluded_stale = 0
        for row in all_rows:
            w_comp, is_stale = encounter_comparability_weight(
                row.get("player_level"),
                row.get("gear_score"),
                player_level,
                gear_score,
            )
            if is_stale or w_comp <= 0.0:
                excluded_stale += 1
                continue
            r_copy = dict(row)
            r_copy["_comp_weight"] = w_comp
            comp_rows.append(r_copy)

        lifetime = self._aggregate_encounter_rows(
            [{**r, "_comp_weight": 1.0} for r in all_rows],
            now_utc=eff_now,
            half_life_days=half_life_days,
        )
        comparable = self._aggregate_encounter_rows(
            comp_rows,
            now_utc=eff_now,
            half_life_days=half_life_days,
        )
        comparable["excluded_stale_count"] = excluded_stale

        return {
            "mob_name": mob_name,
            "norm_mob_name": norm_name,
            "is_partial_identity": is_partial,
            "player_level": player_level,
            "level_band": compute_level_band(player_level),
            "gear_score": gear_score,
            "gear_band": compute_gear_band(gear_score),
            "used_legacy_fallback": used_legacy_fallback,
            "has_encounter_records": len(all_rows) > 0,
            "lifetime": lifetime,
            "comparable": comparable,
        }

    # ------------------------------------------------------------------
    # Phase 3A: Provenance-Aware Knowledge Claims, Evidence & Unparsed Segments
    # ------------------------------------------------------------------
    def _migrate_knowledge_tables(self) -> None:
        claim_cols = {
            row["name"]
            for row in self.conn.execute("PRAGMA table_info(knowledge_claims)").fetchall()
        }
        claim_migrations = (
            ("conflict_slot_key", "TEXT NOT NULL DEFAULT ''"),
            ("assertion_sig", "TEXT NOT NULL DEFAULT ''"),
            ("norm_subject", "TEXT NOT NULL DEFAULT ''"),
            ("source_table", "TEXT"),
            ("source_topic", "TEXT"),
            ("source_entity", "TEXT"),
            ("source_doc_hash", "TEXT"),
            ("applicable_class", "TEXT"),
            ("applicable_race", "TEXT"),
            ("applicable_alignment", "TEXT"),
            ("applicable_min_level", "INTEGER"),
            ("applicable_max_level", "INTEGER"),
            ("applicable_context", "TEXT"),
            ("conditions_json", "TEXT NOT NULL DEFAULT '{}'"),
            ("prerequisites_json", "TEXT NOT NULL DEFAULT '[]'"),
            ("costs_json", "TEXT NOT NULL DEFAULT '{}'"),
            ("effects_json", "TEXT NOT NULL DEFAULT '{}'"),
            ("restrictions_json", "TEXT NOT NULL DEFAULT '{}'"),
            ("verification_status", "TEXT NOT NULL DEFAULT 'unverified'"),
            ("confidence", "REAL NOT NULL DEFAULT 0.35"),
            ("is_ambiguous", "INTEGER NOT NULL DEFAULT 0"),
            ("ambiguity_reason", "TEXT"),
            ("corroboration_count", "INTEGER NOT NULL DEFAULT 0"),
            ("refutation_count", "INTEGER NOT NULL DEFAULT 0"),
            ("has_conflict", "INTEGER NOT NULL DEFAULT 0"),
            ("conflicts_with_json", "TEXT NOT NULL DEFAULT '[]'"),
            ("active", "INTEGER NOT NULL DEFAULT 1"),
            ("superseded_by_claim_id", "INTEGER"),
            ("metadata_json", "TEXT NOT NULL DEFAULT '{}'"),
        )
        for col, col_def in claim_migrations:
            if col not in claim_cols:
                self.conn.execute(f"ALTER TABLE knowledge_claims ADD COLUMN {col} {col_def}")

        ev_cols = {
            row["name"]
            for row in self.conn.execute("PRAGMA table_info(knowledge_claim_evidence)").fetchall()
        }
        ev_migrations = (
            ("source_table", "TEXT"),
            ("source_topic", "TEXT"),
            ("source_entity", "TEXT"),
            ("speaker", "TEXT"),
            ("source_doc_hash", "TEXT"),
            ("conditions_json", "TEXT NOT NULL DEFAULT '{}'"),
            ("details_json", "TEXT NOT NULL DEFAULT '{}'"),
        )
        for col, col_def in ev_migrations:
            if col not in ev_cols:
                self.conn.execute(
                    f"ALTER TABLE knowledge_claim_evidence ADD COLUMN {col} {col_def}"
                )

        unp_cols = {
            row["name"]
            for row in self.conn.execute("PRAGMA table_info(knowledge_unparsed_segments)").fetchall()
        }
        unp_migrations = (
            ("source_entity", "TEXT"),
            ("segment_index", "INTEGER NOT NULL DEFAULT 0"),
            ("source_doc_hash", "TEXT"),
            ("resolved", "INTEGER NOT NULL DEFAULT 0"),
            ("metadata_json", "TEXT NOT NULL DEFAULT '{}'"),
        )
        for col, col_def in unp_migrations:
            if col not in unp_cols:
                self.conn.execute(
                    f"ALTER TABLE knowledge_unparsed_segments ADD COLUMN {col} {col_def}"
                )

        index_ddls = (
            "CREATE INDEX IF NOT EXISTS idx_kc_subject ON knowledge_claims(norm_subject, predicate)",
            "CREATE INDEX IF NOT EXISTS idx_kc_conflict_slot ON knowledge_claims(conflict_slot_key, active)",
            "CREATE INDEX IF NOT EXISTS idx_kc_source ON knowledge_claims(source_type, source_topic)",
            "CREATE INDEX IF NOT EXISTS idx_kc_status ON knowledge_claims(verification_status, is_ambiguous, has_conflict)",
            "CREATE INDEX IF NOT EXISTS idx_kc_domain ON knowledge_claims(domain, active)",
            "CREATE INDEX IF NOT EXISTS idx_kce_claim ON knowledge_claim_evidence(claim_id, observed_at_utc)",
            "CREATE INDEX IF NOT EXISTS idx_kce_hash ON knowledge_claim_evidence(source_text_hash, relation)",
            "CREATE INDEX IF NOT EXISTS idx_kus_topic ON knowledge_unparsed_segments(source_topic, resolved)",
            "CREATE INDEX IF NOT EXISTS idx_kus_reason ON knowledge_unparsed_segments(reason, resolved)",
        )
        for ddl in index_ddls:
            self.conn.execute(ddl)

    def _effective_epoch_and_iso(self, epoch_val: Optional[float] = None) -> tuple[float, str]:
        if epoch_val is not None and not isinstance(epoch_val, bool):
            try:
                f = float(epoch_val)
                if math.isfinite(f):
                    return f, utc_iso_from_epoch(f)
            except (TypeError, ValueError):
                pass
        now_f = float(self._now_utc())
        if not math.isfinite(now_f):
            now_f = time.time()
        return now_f, utc_iso_from_epoch(now_f)

    @staticmethod
    def _json_load_obj(raw: Optional[str], default: Any) -> Any:
        if not raw:
            return default
        try:
            parsed = json.loads(raw)
            return parsed if isinstance(parsed, type(default)) else default
        except Exception:
            return default

    def get_knowledge_claim_evidence(self, claim_id: int) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            """
            SELECT * FROM knowledge_claim_evidence
            WHERE claim_id = ?
            ORDER BY observed_at_utc ASC, id ASC
            """,
            (int(claim_id),),
        ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            d["conditions"] = self._json_load_obj(d.get("conditions_json"), {})
            d["details"] = self._json_load_obj(d.get("details_json"), {})
            out.append(d)
        return out

    def _hydrate_knowledge_claim(
        self, row: sqlite3.Row | dict[str, Any], *, include_evidence: bool = True
    ) -> dict[str, Any]:
        d = dict(row)
        d["conditions"] = self._json_load_obj(d.get("conditions_json"), {})
        d["prerequisites"] = self._json_load_obj(d.get("prerequisites_json"), [])
        d["costs"] = self._json_load_obj(d.get("costs_json"), {})
        d["effects"] = self._json_load_obj(d.get("effects_json"), {})
        d["restrictions"] = self._json_load_obj(d.get("restrictions_json"), {})
        d["conflicts_with"] = [
            int(x) for x in self._json_load_obj(d.get("conflicts_with_json"), [])
        ]
        d["metadata"] = self._json_load_obj(d.get("metadata_json"), {})
        d["is_ambiguous"] = bool(d.get("is_ambiguous"))
        d["has_conflict"] = bool(d.get("has_conflict"))
        d["active"] = bool(d.get("active", 1))
        if include_evidence and d.get("id") is not None:
            d["evidence"] = self.get_knowledge_claim_evidence(int(d["id"]))
        return d

    def get_knowledge_claim(
        self, claim_id: int, *, include_evidence: bool = True
    ) -> Optional[dict[str, Any]]:
        row = self.conn.execute(
            "SELECT * FROM knowledge_claims WHERE id = ?",
            (int(claim_id),),
        ).fetchone()
        if not row:
            return None
        return self._hydrate_knowledge_claim(row, include_evidence=include_evidence)

    def _insert_claim_evidence_row(
        self,
        *,
        claim_id: int,
        evidence_type: str,
        relation: str,
        source_type: str,
        source_table: Optional[str],
        source_topic: Optional[str],
        source_entity: Optional[str],
        speaker: Optional[str],
        source_text: str,
        source_text_hash: str,
        source_doc_hash: Optional[str],
        parser_version: str,
        conditions: Optional[dict[str, Any]],
        details: Optional[dict[str, Any]],
        observed_at_utc: float,
        observed_at_iso: str,
        dedup_exact_provenance: bool = False,
    ) -> Optional[int]:
        if dedup_exact_provenance:
            existing = self.conn.execute(
                """
                SELECT id FROM knowledge_claim_evidence
                WHERE claim_id = ?
                  AND relation IN ('origin', 'duplicate')
                  AND source_type = ?
                  AND COALESCE(source_topic, '') = ?
                  AND source_text_hash = ?
                  AND COALESCE(source_doc_hash, '') = ?
                  AND COALESCE(speaker, '') = ?
                  AND parser_version = ?
                LIMIT 1
                """,
                (
                    int(claim_id),
                    source_type,
                    source_topic or "",
                    source_text_hash,
                    source_doc_hash or "",
                    speaker or "",
                    parser_version,
                ),
            ).fetchone()
            if existing:
                return None

        cur = self.conn.execute(
            """
            INSERT INTO knowledge_claim_evidence (
                claim_id, evidence_type, relation, source_type, source_table,
                source_topic, source_entity, speaker, source_text, source_text_hash,
                source_doc_hash, parser_version, conditions_json, details_json,
                observed_at_utc, observed_at_iso
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                int(claim_id),
                evidence_type,
                relation,
                source_type,
                source_table,
                source_topic,
                source_entity,
                speaker,
                source_text,
                source_text_hash,
                source_doc_hash,
                parser_version,
                json.dumps(conditions or {}, sort_keys=True),
                json.dumps(details or {}, sort_keys=True),
                observed_at_utc,
                observed_at_iso,
            ),
        )
        return int(cur.lastrowid)

    def _recompute_knowledge_claim_verification(
        self, claim_id: int, *, now_utc: float, now_iso: str
    ) -> None:
        row = self.conn.execute(
            "SELECT verification_status, is_ambiguous, source_type, active FROM knowledge_claims WHERE id = ?",
            (int(claim_id),),
        ).fetchone()
        if not row:
            return
        if int(row["active"] or 0) == 0 or row["verification_status"] == "superseded":
            return

        counts_rows = self.conn.execute(
            """
            SELECT relation, COUNT(*) AS c
            FROM knowledge_claim_evidence
            WHERE claim_id = ? AND relation IN ('corroborates', 'refutes')
            GROUP BY relation
            """,
            (int(claim_id),),
        ).fetchall()
        counts = {r["relation"]: int(r["c"]) for r in counts_rows}
        corr = counts.get("corroborates", 0)
        ref = counts.get("refutes", 0)
        is_ambig = bool(row["is_ambiguous"])
        src_type = str(row["source_type"] or "help")

        if corr > 0 and ref == 0:
            status = "corroborated"
            if is_ambig:
                conf = min(0.85, 0.48 + 0.12 * min(corr, 3))
            else:
                conf = min(0.95, 0.58 + 0.14 * min(corr, 3))
        elif corr > 0 and ref > 0:
            status = "partially_supported"
            ratio = float(corr) / float(corr + ref)
            conf = max(0.15, min(0.75, 0.25 + 0.45 * ratio))
        elif corr == 0 and ref > 0:
            status = "refuted"
            conf = max(0.05, 0.20 / (1.0 + 0.5 * float(ref - 1)))
        else:
            status = "ambiguous" if is_ambig else "unverified"
            if is_ambig:
                conf = 0.20
            elif src_type == "player":
                conf = 0.25
            elif src_type in ("empirical", "experimental"):
                conf = 0.45
            else:
                conf = 0.40

        self.conn.execute(
            """
            UPDATE knowledge_claims
            SET corroboration_count = ?,
                refutation_count = ?,
                verification_status = ?,
                confidence = ?,
                updated_at_utc = ?,
                updated_at_iso = ?
            WHERE id = ?
            """,
            (corr, ref, status, round(float(conf), 4), now_utc, now_iso, int(claim_id)),
        )

    def link_conflicting_knowledge_claims(
        self,
        claim_id_a: int,
        claim_id_b: int,
        *,
        reason: str,
        observed_at_utc: Optional[float] = None,
    ) -> bool:
        a = int(claim_id_a)
        b = int(claim_id_b)
        if a == b:
            return False
        row_a = self.conn.execute("SELECT * FROM knowledge_claims WHERE id = ?", (a,)).fetchone()
        row_b = self.conn.execute("SELECT * FROM knowledge_claims WHERE id = ?", (b,)).fetchone()
        if not row_a or not row_b:
            return False
        now_f, now_iso = self._effective_epoch_and_iso(observed_at_utc)

        list_a = [int(x) for x in self._json_load_obj(row_a["conflicts_with_json"], [])]
        list_b = [int(x) for x in self._json_load_obj(row_b["conflicts_with_json"], [])]
        changed = False
        if b not in list_a:
            list_a.append(b)
            list_a.sort()
            self.conn.execute(
                """
                UPDATE knowledge_claims
                SET has_conflict = 1, conflicts_with_json = ?, updated_at_utc = ?, updated_at_iso = ?
                WHERE id = ?
                """,
                (json.dumps(list_a), now_f, now_iso, a),
            )
            self._insert_claim_evidence_row(
                claim_id=a,
                evidence_type="conflict_detected",
                relation="conflicts_with",
                source_type=str(row_b["source_type"]),
                source_table=row_b["source_table"],
                source_topic=row_b["source_topic"],
                source_entity=row_b["source_entity"],
                speaker=None,
                source_text=str(row_b["source_text"]),
                source_text_hash=str(row_b["source_text_hash"]),
                source_doc_hash=row_b["source_doc_hash"],
                parser_version=str(row_b["parser_version"]),
                conditions=self._json_load_obj(row_b["conditions_json"], {}),
                details={"conflicting_claim_id": b, "conflict_reason": reason},
                observed_at_utc=now_f,
                observed_at_iso=now_iso,
            )
            changed = True

        if a not in list_b:
            list_b.append(a)
            list_b.sort()
            self.conn.execute(
                """
                UPDATE knowledge_claims
                SET has_conflict = 1, conflicts_with_json = ?, updated_at_utc = ?, updated_at_iso = ?
                WHERE id = ?
                """,
                (json.dumps(list_b), now_f, now_iso, b),
            )
            self._insert_claim_evidence_row(
                claim_id=b,
                evidence_type="conflict_detected",
                relation="conflicts_with",
                source_type=str(row_a["source_type"]),
                source_table=row_a["source_table"],
                source_topic=row_a["source_topic"],
                source_entity=row_a["source_entity"],
                speaker=None,
                source_text=str(row_a["source_text"]),
                source_text_hash=str(row_a["source_text_hash"]),
                source_doc_hash=row_a["source_doc_hash"],
                parser_version=str(row_a["parser_version"]),
                conditions=self._json_load_obj(row_a["conditions_json"], {}),
                details={"conflicting_claim_id": a, "conflict_reason": reason},
                observed_at_utc=now_f,
                observed_at_iso=now_iso,
            )
            changed = True

        if changed:
            self.conn.commit()
        return changed

    def upsert_knowledge_claim(
        self,
        *,
        claim_key: str,
        conflict_slot_key: str,
        assertion_sig: str,
        domain: str,
        subject: str,
        norm_subject: str,
        predicate: str,
        claim_summary: str,
        source_type: str,
        source_text: str,
        source_text_hash: str,
        parser_version: str,
        source_table: Optional[str] = None,
        source_topic: Optional[str] = None,
        source_entity: Optional[str] = None,
        source_doc_hash: Optional[str] = None,
        speaker: Optional[str] = None,
        applicable_class: Optional[str] = None,
        applicable_race: Optional[str] = None,
        applicable_alignment: Optional[str] = None,
        applicable_min_level: Optional[int] = None,
        applicable_max_level: Optional[int] = None,
        applicable_context: Optional[str] = None,
        conditions: Optional[dict[str, Any]] = None,
        prerequisites: Optional[list[Any]] = None,
        costs: Optional[dict[str, Any]] = None,
        effects: Optional[dict[str, Any]] = None,
        restrictions: Optional[dict[str, Any]] = None,
        confidence: Optional[float] = None,
        is_ambiguous: bool = False,
        ambiguity_reason: Optional[str] = None,
        metadata: Optional[dict[str, Any]] = None,
        observed_at_utc: Optional[float] = None,
        supersede_same_topic_revisions: bool = True,
    ) -> dict[str, Any]:
        clean_src_type = str(source_type or "").strip().lower()
        if clean_src_type not in ("help", "player", "empirical", "experimental"):
            raise ValueError(f"Unsupported knowledge source_type: {source_type!r}")
        if not str(source_text or "").strip():
            raise ValueError("source_text must be non-empty")

        now_f, now_iso = self._effective_epoch_and_iso(observed_at_utc)

        # Conservative initial confidence & verification_status:
        # Help extraction & player input MUST NEVER be promoted straight to verified/validated.
        if is_ambiguous:
            init_status = "ambiguous"
            max_conf = 0.25
            default_conf = 0.20
        elif clean_src_type == "player":
            init_status = "unverified"
            max_conf = 0.30
            default_conf = 0.25
        elif clean_src_type in ("empirical", "experimental"):
            init_status = "unverified"
            max_conf = 0.50
            default_conf = 0.45
        else:
            init_status = "unverified"
            max_conf = 0.45
            default_conf = 0.40

        eff_conf = default_conf if confidence is None else max(0.0, min(max_conf, float(confidence)))

        # 1. Exact duplicate detection via claim_key
        existing = self.conn.execute(
            "SELECT * FROM knowledge_claims WHERE claim_key = ?",
            (claim_key,),
        ).fetchone()
        if existing is not None:
            cid = int(existing["id"])
            ev_type = "re_extraction" if clean_src_type == "help" else "duplicate_report"
            ev_id = self._insert_claim_evidence_row(
                claim_id=cid,
                evidence_type=ev_type,
                relation="duplicate",
                source_type=clean_src_type,
                source_table=source_table,
                source_topic=source_topic,
                source_entity=source_entity,
                speaker=speaker,
                source_text=source_text,
                source_text_hash=source_text_hash,
                source_doc_hash=source_doc_hash,
                parser_version=parser_version,
                conditions=conditions,
                details={
                    "action": "duplicate_detected",
                    "claim_summary": claim_summary,
                },
                observed_at_utc=now_f,
                observed_at_iso=now_iso,
                dedup_exact_provenance=True,
            )
            if ev_id is not None:
                self.conn.execute(
                    "UPDATE knowledge_claims SET updated_at_utc = ?, updated_at_iso = ? WHERE id = ?",
                    (now_f, now_iso, cid),
                )
            self.conn.commit()
            claim = self.get_knowledge_claim(cid, include_evidence=True)
            assert claim is not None
            claim["action"] = "duplicate" if ev_id is not None else "unchanged"
            return claim

        # 2. If a crawled help topic changed (same source_topic + conflict_slot_key + older source_doc_hash),
        # preserve earlier version provenance and update/supersede cleanly.
        revised_prior_ids: list[int] = []
        if (
            supersede_same_topic_revisions
            and clean_src_type == "help"
            and source_topic
            and source_doc_hash
        ):
            prior_rows = self.conn.execute(
                """
                SELECT * FROM knowledge_claims
                WHERE active = 1
                  AND source_type = 'help'
                  AND UPPER(COALESCE(source_topic, '')) = UPPER(?)
                  AND conflict_slot_key = ?
                  AND COALESCE(source_doc_hash, '') != ?
                """,
                (source_topic, conflict_slot_key, source_doc_hash),
            ).fetchall()
            for pr in prior_rows:
                revised_prior_ids.append(int(pr["id"]))

        # 3. Insert new candidate claim
        cur = self.conn.execute(
            """
            INSERT INTO knowledge_claims (
                claim_key, conflict_slot_key, assertion_sig, domain, subject, norm_subject,
                predicate, claim_summary, source_type, source_table, source_topic,
                source_entity, source_text, source_text_hash, source_doc_hash,
                parser_version, applicable_class, applicable_race, applicable_alignment,
                applicable_min_level, applicable_max_level, applicable_context,
                conditions_json, prerequisites_json, costs_json, effects_json,
                restrictions_json, verification_status, confidence, is_ambiguous,
                ambiguity_reason, corroboration_count, refutation_count,
                has_conflict, conflicts_with_json, active, superseded_by_claim_id,
                metadata_json, captured_at_utc, captured_at_iso, updated_at_utc, updated_at_iso
            ) VALUES (
                ?, ?, ?, ?, ?, ?,
                ?, ?, ?, ?, ?,
                ?, ?, ?, ?,
                ?, ?, ?, ?,
                ?, ?, ?,
                ?, ?, ?, ?,
                ?, ?, ?, ?,
                ?, 0, 0,
                0, '[]', 1, NULL,
                ?, ?, ?, ?, ?
            )
            """,
            (
                claim_key,
                conflict_slot_key,
                assertion_sig,
                domain.strip().lower(),
                subject.strip(),
                norm_subject.strip().lower(),
                predicate.strip().lower(),
                claim_summary.strip(),
                clean_src_type,
                source_table,
                source_topic,
                source_entity,
                source_text,
                source_text_hash,
                source_doc_hash,
                parser_version,
                applicable_class,
                applicable_race,
                applicable_alignment,
                int(applicable_min_level) if applicable_min_level is not None else None,
                int(applicable_max_level) if applicable_max_level is not None else None,
                applicable_context,
                json.dumps(conditions or {}, sort_keys=True),
                json.dumps(prerequisites or [], sort_keys=True),
                json.dumps(costs or {}, sort_keys=True),
                json.dumps(effects or {}, sort_keys=True),
                json.dumps(restrictions or {}, sort_keys=True),
                init_status,
                round(float(eff_conf), 4),
                1 if is_ambiguous else 0,
                ambiguity_reason,
                json.dumps(metadata or {}, sort_keys=True),
                now_f,
                now_iso,
                now_f,
                now_iso,
            ),
        )
        new_id = int(cur.lastrowid)

        origin_ev_type = {
            "help": "help_extraction",
            "player": "player_statement",
            "empirical": "empirical_observation",
            "experimental": "experimental_test",
        }[clean_src_type]
        self._insert_claim_evidence_row(
            claim_id=new_id,
            evidence_type=origin_ev_type,
            relation="origin",
            source_type=clean_src_type,
            source_table=source_table,
            source_topic=source_topic,
            source_entity=source_entity,
            speaker=speaker,
            source_text=source_text,
            source_text_hash=source_text_hash,
            source_doc_hash=source_doc_hash,
            parser_version=parser_version,
            conditions=conditions,
            details={"claim_summary": claim_summary},
            observed_at_utc=now_f,
            observed_at_iso=now_iso,
        )

        # Preserve prior help-topic versions when topic text changed
        for pid in revised_prior_ids:
            prior_row = self.conn.execute(
                "SELECT * FROM knowledge_claims WHERE id = ?", (pid,)
            ).fetchone()
            if prior_row:
                self.conn.execute(
                    """
                    UPDATE knowledge_claims
                    SET active = 0,
                        verification_status = 'superseded',
                        superseded_by_claim_id = ?,
                        updated_at_utc = ?,
                        updated_at_iso = ?
                    WHERE id = ?
                    """,
                    (new_id, now_f, now_iso, pid),
                )
                self._insert_claim_evidence_row(
                    claim_id=new_id,
                    evidence_type="claim_update",
                    relation="update",
                    source_type=str(prior_row["source_type"]),
                    source_table=prior_row["source_table"],
                    source_topic=prior_row["source_topic"],
                    source_entity=prior_row["source_entity"],
                    speaker=None,
                    source_text=str(prior_row["source_text"]),
                    source_text_hash=str(prior_row["source_text_hash"]),
                    source_doc_hash=prior_row["source_doc_hash"],
                    parser_version=str(prior_row["parser_version"]),
                    conditions=self._json_load_obj(prior_row["conditions_json"], {}),
                    details={"supersedes_claim_id": pid, "prior_summary": prior_row["claim_summary"]},
                    observed_at_utc=now_f,
                    observed_at_iso=now_iso,
                )

        self.conn.commit()
        claim = self.get_knowledge_claim(new_id, include_evidence=True)
        assert claim is not None
        claim["action"] = "created"
        return claim

    def update_knowledge_claim(
        self,
        claim_id: int,
        *,
        source_text: Optional[str] = None,
        source_text_hash: Optional[str] = None,
        source_doc_hash: Optional[str] = None,
        claim_summary: Optional[str] = None,
        claim_key: Optional[str] = None,
        conflict_slot_key: Optional[str] = None,
        assertion_sig: Optional[str] = None,
        parser_version: Optional[str] = None,
        conditions: Optional[dict[str, Any]] = None,
        prerequisites: Optional[list[Any]] = None,
        costs: Optional[dict[str, Any]] = None,
        effects: Optional[dict[str, Any]] = None,
        restrictions: Optional[dict[str, Any]] = None,
        applicable_class: Optional[str] = None,
        applicable_race: Optional[str] = None,
        applicable_alignment: Optional[str] = None,
        applicable_min_level: Optional[int] = None,
        applicable_max_level: Optional[int] = None,
        applicable_context: Optional[str] = None,
        is_ambiguous: Optional[bool] = None,
        ambiguity_reason: Optional[str] = None,
        metadata: Optional[dict[str, Any]] = None,
        update_reason: str = "claim_revised",
        speaker: Optional[str] = None,
        observed_at_utc: Optional[float] = None,
    ) -> dict[str, Any]:
        cid = int(claim_id)
        existing = self.conn.execute(
            "SELECT * FROM knowledge_claims WHERE id = ?", (cid,)
        ).fetchone()
        if existing is None:
            raise KeyError(f"Unknown knowledge_claims id: {cid}")

        now_f, now_iso = self._effective_epoch_and_iso(observed_at_utc)

        # Always snapshot the previous state into knowledge_claim_evidence BEFORE updating
        self._insert_claim_evidence_row(
            claim_id=cid,
            evidence_type="claim_update",
            relation="update",
            source_type=str(existing["source_type"]),
            source_table=existing["source_table"],
            source_topic=existing["source_topic"],
            source_entity=existing["source_entity"],
            speaker=speaker,
            source_text=str(existing["source_text"]),
            source_text_hash=str(existing["source_text_hash"]),
            source_doc_hash=existing["source_doc_hash"],
            parser_version=str(existing["parser_version"]),
            conditions=self._json_load_obj(existing["conditions_json"], {}),
            details={
                "reason": update_reason,
                "previous_summary": existing["claim_summary"],
                "previous_costs": self._json_load_obj(existing["costs_json"], {}),
                "previous_effects": self._json_load_obj(existing["effects_json"], {}),
                "previous_restrictions": self._json_load_obj(existing["restrictions_json"], {}),
                "previous_prerequisites": self._json_load_obj(existing["prerequisites_json"], []),
                "previous_updated_at_utc": existing["updated_at_utc"],
            },
            observed_at_utc=now_f,
            observed_at_iso=now_iso,
        )

        new_src_text = source_text if source_text is not None else str(existing["source_text"])
        new_src_hash = source_text_hash if source_text_hash is not None else str(existing["source_text_hash"])
        new_doc_hash = source_doc_hash if source_doc_hash is not None else existing["source_doc_hash"]
        new_summary = claim_summary if claim_summary is not None else str(existing["claim_summary"])
        new_ckey = claim_key if claim_key is not None else str(existing["claim_key"])
        new_slot = conflict_slot_key if conflict_slot_key is not None else str(existing["conflict_slot_key"])
        new_asig = assertion_sig if assertion_sig is not None else str(existing["assertion_sig"])
        new_pver = parser_version if parser_version is not None else str(existing["parser_version"])
        new_cond = (
            json.dumps(conditions, sort_keys=True)
            if conditions is not None
            else str(existing["conditions_json"])
        )
        new_prereq = (
            json.dumps(prerequisites, sort_keys=True)
            if prerequisites is not None
            else str(existing["prerequisites_json"])
        )
        new_costs = (
            json.dumps(costs, sort_keys=True)
            if costs is not None
            else str(existing["costs_json"])
        )
        new_effects = (
            json.dumps(effects, sort_keys=True)
            if effects is not None
            else str(existing["effects_json"])
        )
        new_restr = (
            json.dumps(restrictions, sort_keys=True)
            if restrictions is not None
            else str(existing["restrictions_json"])
        )
        new_meta = (
            json.dumps({**self._json_load_obj(existing["metadata_json"], {}), **metadata}, sort_keys=True)
            if metadata is not None
            else str(existing["metadata_json"])
        )
        new_ambig = (
            (1 if is_ambiguous else 0)
            if is_ambiguous is not None
            else int(existing["is_ambiguous"] or 0)
        )
        new_ambig_reason = (
            ambiguity_reason if ambiguity_reason is not None else existing["ambiguity_reason"]
        )

        self.conn.execute(
            """
            UPDATE knowledge_claims
            SET claim_key = ?,
                conflict_slot_key = ?,
                assertion_sig = ?,
                claim_summary = ?,
                source_text = ?,
                source_text_hash = ?,
                source_doc_hash = ?,
                parser_version = ?,
                applicable_class = COALESCE(?, applicable_class),
                applicable_race = COALESCE(?, applicable_race),
                applicable_alignment = COALESCE(?, applicable_alignment),
                applicable_min_level = COALESCE(?, applicable_min_level),
                applicable_max_level = COALESCE(?, applicable_max_level),
                applicable_context = COALESCE(?, applicable_context),
                conditions_json = ?,
                prerequisites_json = ?,
                costs_json = ?,
                effects_json = ?,
                restrictions_json = ?,
                is_ambiguous = ?,
                ambiguity_reason = ?,
                metadata_json = ?,
                updated_at_utc = ?,
                updated_at_iso = ?
            WHERE id = ?
            """,
            (
                new_ckey,
                new_slot,
                new_asig,
                new_summary,
                new_src_text,
                new_src_hash,
                new_doc_hash,
                new_pver,
                applicable_class,
                applicable_race,
                applicable_alignment,
                int(applicable_min_level) if applicable_min_level is not None else None,
                int(applicable_max_level) if applicable_max_level is not None else None,
                applicable_context,
                new_cond,
                new_prereq,
                new_costs,
                new_effects,
                new_restr,
                new_ambig,
                new_ambig_reason,
                new_meta,
                now_f,
                now_iso,
                cid,
            ),
        )
        self._recompute_knowledge_claim_verification(cid, now_utc=now_f, now_iso=now_iso)
        self.conn.commit()
        updated = self.get_knowledge_claim(cid, include_evidence=True)
        assert updated is not None
        updated["action"] = "updated"
        return updated

    def record_knowledge_claim_evidence(
        self,
        claim_id: int,
        *,
        relation: str,
        source_type: str,
        source_text: str,
        source_text_hash: Optional[str] = None,
        evidence_type: Optional[str] = None,
        source_table: Optional[str] = None,
        source_topic: Optional[str] = None,
        source_entity: Optional[str] = None,
        speaker: Optional[str] = None,
        parser_version: str = "phase3a_evidence_v1",
        conditions: Optional[dict[str, Any]] = None,
        details: Optional[dict[str, Any]] = None,
        observed_at_utc: Optional[float] = None,
    ) -> dict[str, Any]:
        cid = int(claim_id)
        existing = self.conn.execute(
            "SELECT * FROM knowledge_claims WHERE id = ?", (cid,)
        ).fetchone()
        if existing is None:
            raise KeyError(f"Unknown knowledge_claims id: {cid}")

        clean_rel = str(relation or "").strip().lower()
        if clean_rel not in ("corroborates", "refutes", "duplicate", "update", "conflicts_with"):
            raise ValueError(f"Unsupported evidence relation: {relation!r}")
        clean_src_type = str(source_type or "").strip().lower()
        if clean_src_type not in ("help", "player", "empirical", "experimental"):
            raise ValueError(f"Unsupported evidence source_type: {source_type!r}")
        if not str(source_text or "").strip():
            raise ValueError("source_text must be non-empty")

        now_f, now_iso = self._effective_epoch_and_iso(observed_at_utc)
        eff_hash = source_text_hash or hashlib.sha256(source_text.encode("utf-8")).hexdigest()
        eff_ev_type = evidence_type or (
            f"{clean_src_type}_{'corroboration' if clean_rel == 'corroborates' else 'refutation' if clean_rel == 'refutes' else clean_rel}"
        )
        self._insert_claim_evidence_row(
            claim_id=cid,
            evidence_type=eff_ev_type,
            relation=clean_rel,
            source_type=clean_src_type,
            source_table=source_table,
            source_topic=source_topic,
            source_entity=source_entity,
            speaker=speaker,
            source_text=source_text,
            source_text_hash=eff_hash,
            source_doc_hash=None,
            parser_version=parser_version,
            conditions=conditions,
            details=details,
            observed_at_utc=now_f,
            observed_at_iso=now_iso,
        )
        self._recompute_knowledge_claim_verification(cid, now_utc=now_f, now_iso=now_iso)
        self.conn.commit()
        out = self.get_knowledge_claim(cid, include_evidence=True)
        assert out is not None
        return out

    def query_knowledge_claims(
        self,
        *,
        subject: Optional[str] = None,
        domain: Optional[str] = None,
        predicate: Optional[str] = None,
        source_type: Optional[str] = None,
        source_topic: Optional[str] = None,
        verification_status: Optional[str] = None,
        is_ambiguous: Optional[bool] = None,
        has_conflict: Optional[bool] = None,
        conflict_slot_key: Optional[str] = None,
        class_name: Optional[str] = None,
        race: Optional[str] = None,
        alignment: Optional[str] = None,
        level: Optional[int] = None,
        include_inactive: bool = False,
        include_evidence: bool = False,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if not include_inactive:
            clauses.append("active = 1")
        if subject is not None:
            clauses.append("(norm_subject = LOWER(?) OR LOWER(subject) = LOWER(?))")
            s = subject.strip()
            params.extend([s, s])
        if domain is not None:
            clauses.append("LOWER(domain) = LOWER(?)")
            params.append(domain.strip())
        if predicate is not None:
            clauses.append("LOWER(predicate) = LOWER(?)")
            params.append(predicate.strip())
        if source_type is not None:
            clauses.append("LOWER(source_type) = LOWER(?)")
            params.append(source_type.strip())
        if source_topic is not None:
            clauses.append("LOWER(COALESCE(source_topic, '')) = LOWER(?)")
            params.append(source_topic.strip())
        if verification_status is not None:
            clauses.append("LOWER(verification_status) = LOWER(?)")
            params.append(verification_status.strip())
        if is_ambiguous is not None:
            clauses.append("is_ambiguous = ?")
            params.append(1 if is_ambiguous else 0)
        if has_conflict is not None:
            clauses.append("has_conflict = ?")
            params.append(1 if has_conflict else 0)
        if conflict_slot_key is not None:
            clauses.append("conflict_slot_key = ?")
            params.append(conflict_slot_key)

        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = self.conn.execute(
            f"SELECT * FROM knowledge_claims {where} ORDER BY id ASC LIMIT ?",
            tuple(params + [int(limit)]),
        ).fetchall()

        out: list[dict[str, Any]] = []
        for r in rows:
            claim = self._hydrate_knowledge_claim(r, include_evidence=include_evidence)
            cond = claim.get("conditions") or {}
            if class_name is not None:
                c_low = class_name.strip().lower()
                c_app = (claim.get("applicable_class") or "").strip().lower()
                c_list = [str(x).strip().lower() for x in (cond.get("classes") or [])]
                if c_app != c_low and c_low not in c_list:
                    continue
            if race is not None:
                r_low = race.strip().lower()
                r_app = (claim.get("applicable_race") or "").strip().lower()
                r_list = [str(x).strip().lower() for x in (cond.get("races") or [])]
                if r_app != r_low and r_low not in r_list:
                    continue
            if alignment is not None:
                a_low = alignment.strip().lower()
                a_app = (claim.get("applicable_alignment") or "").strip().lower()
                a_list = [str(x).strip().lower() for x in (cond.get("alignments") or [])]
                if a_app != a_low and a_low not in a_list:
                    continue
            if level is not None:
                lvl = int(level)
                min_l = claim.get("applicable_min_level")
                max_l = claim.get("applicable_max_level")
                if min_l is not None and lvl < int(min_l):
                    continue
                if max_l is not None and lvl > int(max_l):
                    continue
            out.append(claim)
        return out

    def upsert_knowledge_unparsed_segment(
        self,
        *,
        source_topic: str,
        raw_text: str,
        plain_text: str,
        text_hash: str,
        reason: str,
        parser_version: str,
        source_table: str = "help_topics",
        source_entity: Optional[str] = None,
        segment_index: int = 0,
        source_doc_hash: Optional[str] = None,
        metadata: Optional[dict[str, Any]] = None,
        captured_at_utc: Optional[float] = None,
    ) -> dict[str, Any]:
        now_f, now_iso = self._effective_epoch_and_iso(captured_at_utc)
        self.conn.execute(
            """
            INSERT INTO knowledge_unparsed_segments (
                source_table, source_topic, source_entity, segment_index,
                raw_text, plain_text, text_hash, source_doc_hash, reason,
                parser_version, resolved, metadata_json, captured_at_utc, captured_at_iso
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?)
            ON CONFLICT(source_table, source_topic, text_hash, parser_version) DO UPDATE SET
                segment_index = excluded.segment_index,
                source_entity = COALESCE(excluded.source_entity, knowledge_unparsed_segments.source_entity),
                source_doc_hash = COALESCE(excluded.source_doc_hash, knowledge_unparsed_segments.source_doc_hash),
                reason = excluded.reason,
                metadata_json = excluded.metadata_json
            """,
            (
                source_table,
                source_topic.strip(),
                source_entity,
                int(segment_index),
                raw_text,
                plain_text,
                text_hash,
                source_doc_hash,
                reason,
                parser_version,
                json.dumps(metadata or {}, sort_keys=True),
                now_f,
                now_iso,
            ),
        )
        self.conn.commit()
        row = self.conn.execute(
            """
            SELECT * FROM knowledge_unparsed_segments
            WHERE source_table = ? AND source_topic = ? AND text_hash = ? AND parser_version = ?
            """,
            (source_table, source_topic.strip(), text_hash, parser_version),
        ).fetchone()
        d = dict(row) if row else {}
        d["metadata"] = self._json_load_obj(d.get("metadata_json"), {})
        return d

    def get_knowledge_unparsed_segments(
        self,
        *,
        source_topic: Optional[str] = None,
        reason: Optional[str] = None,
        include_resolved: bool = False,
        limit: int = 500,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if not include_resolved:
            clauses.append("resolved = 0")
        if source_topic is not None:
            clauses.append("LOWER(source_topic) = LOWER(?)")
            params.append(source_topic.strip())
        if reason is not None:
            clauses.append("LOWER(reason) = LOWER(?)")
            params.append(reason.strip())
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = self.conn.execute(
            f"""
            SELECT * FROM knowledge_unparsed_segments
            {where}
            ORDER BY source_topic ASC, segment_index ASC, id ASC
            LIMIT ?
            """,
            tuple(params + [int(limit)]),
        ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            d["metadata"] = self._json_load_obj(d.get("metadata_json"), {})
            d["resolved"] = bool(d.get("resolved"))
            out.append(d)
        return out

    def get_knowledge_claims_summary(self) -> dict[str, Any]:
        total_claims = int(
            (self.conn.execute("SELECT COUNT(*) AS c FROM knowledge_claims WHERE active = 1").fetchone() or {"c": 0})["c"]
        )
        total_evidence = int(
            (self.conn.execute("SELECT COUNT(*) AS c FROM knowledge_claim_evidence").fetchone() or {"c": 0})["c"]
        )
        unparsed_count = int(
            (self.conn.execute("SELECT COUNT(*) AS c FROM knowledge_unparsed_segments WHERE resolved = 0").fetchone() or {"c": 0})["c"]
        )
        by_status: dict[str, int] = {}
        for r in self.conn.execute(
            "SELECT verification_status, COUNT(*) AS c FROM knowledge_claims WHERE active = 1 GROUP BY verification_status"
        ).fetchall():
            by_status[str(r["verification_status"])] = int(r["c"])

        by_source: dict[str, int] = {}
        for r in self.conn.execute(
            "SELECT source_type, COUNT(*) AS c FROM knowledge_claims WHERE active = 1 GROUP BY source_type"
        ).fetchall():
            by_source[str(r["source_type"])] = int(r["c"])

        ambiguous_count = int(
            (self.conn.execute("SELECT COUNT(*) AS c FROM knowledge_claims WHERE active = 1 AND is_ambiguous = 1").fetchone() or {"c": 0})["c"]
        )
        conflict_count = int(
            (self.conn.execute("SELECT COUNT(*) AS c FROM knowledge_claims WHERE active = 1 AND has_conflict = 1").fetchone() or {"c": 0})["c"]
        )
        help_topics_total = int(
            (self.conn.execute("SELECT COUNT(*) AS c FROM help_topics").fetchone() or {"c": 0})["c"]
        )
        help_topics_with_body = int(
            (self.conn.execute("SELECT COUNT(*) AS c FROM help_topics WHERE body_plain IS NOT NULL AND TRIM(body_plain) != ''").fetchone() or {"c": 0})["c"]
        )
        return {
            "help_topics_total": help_topics_total,
            "help_topics_with_body": help_topics_with_body,
            "total_active_claims": total_claims,
            "total_evidence_rows": total_evidence,
            "ambiguous_claims": ambiguous_count,
            "conflicting_claims": conflict_count,
            "unparsed_segments": unparsed_count,
            "by_status": by_status,
            "by_source_type": by_source,
        }

    # ------------------------------------------------------------------
    # Cartobot-Harvested Capabilities: Area Safety, Nav Guards, Portals, Transports, Gear History
    # ------------------------------------------------------------------
    def update_area_safety(self, area_name: str, **fields: Any) -> None:
        clean_name = str(area_name or "").strip()
        if not clean_name:
            return
        existing = self.get_area(clean_name)
        db_name = str(existing["name"]) if existing else clean_name
        if not existing:
            self.upsert_area(name=db_name, raw_line=db_name)
        allowed_cols = {
            "aggression_risk",
            "recall_policy",
            "escape_behavior",
            "verified_escape_methods_json",
            "safe_return_route_json",
            "entry_restrictions_json",
            "exploration_status",
            "quarantined_until_utc",
            "quarantine_reason",
            "deaths_recent_count",
            "profitability_score",
            "worn_out_until_utc",
            "rec_min_level",
            "rec_max_level",
            "avg_mob_level",
        }
        filtered: dict[str, Any] = {}
        for k, v in fields.items():
            if k in allowed_cols:
                filtered[k] = v
            elif k == "safety":
                sval = str(v or "").strip().lower()
                filtered.setdefault(
                    "aggression_risk",
                    "high" if sval in ("danger", "dangerous") else (sval or "unknown"),
                )
            elif k == "safe_min_level" and v is not None:
                filtered.setdefault("rec_min_level", int(v))
            elif k == "verified_escape_methods" and isinstance(v, (list, tuple)):
                filtered["verified_escape_methods_json"] = json.dumps(list(v))
            elif k == "safe_return_route" and isinstance(v, (list, tuple)):
                filtered["safe_return_route_json"] = json.dumps(list(v))
            elif k == "entry_restrictions" and isinstance(v, dict):
                filtered["entry_restrictions_json"] = json.dumps(v, sort_keys=True)
        if not filtered:
            return
        cols_sql = ", ".join(f"{col} = ?" for col in filtered)
        vals = list(filtered.values()) + [db_name]
        self.conn.execute(f"UPDATE areas SET {cols_sql} WHERE name = ?", vals)
        self.conn.commit()
        self.invalidate_edges_cache()

    def is_room_protected_service_hub(self, room_key: Optional[str]) -> bool:
        if not room_key:
            return False
        row = self.conn.execute(
            "SELECT title, description, is_quest_hub, is_hub_room FROM rooms WHERE room_key = ?",
            (room_key,),
        ).fetchone()
        if not row:
            return False
        if int(row["is_quest_hub"] or 0) == 1 or int(row["is_hub_room"] or 0) == 1:
            return True
        text = f"{row['title'] or ''} {row['description'] or ''}".lower()
        return any(tok in text for tok in ("healer", "temple", "shrine", "altar", "recall", "bank", "trainer", "guildmaster", "apothecary", "sanctuary"))

    def is_area_protected_hub(self, area_name: Optional[str]) -> bool:
        clean = str(area_name or "").strip().lower()
        if not clean:
            return False
        if clean in ("knat", "city of knat", "hilorex"):
            return True
        row = self.conn.execute(
            "SELECT COUNT(*) AS c FROM rooms WHERE LOWER(area) = LOWER(?) AND (is_quest_hub = 1 OR is_hub_room = 1)",
            (area_name,),
        ).fetchone()
        return bool(row and int(row["c"] or 0) > 0)

    def quarantine_area(
        self,
        area_name: str,
        *,
        duration_sec: float = 1800.0,
        reason: str = "deaths_or_maul",
        now_utc: Optional[float] = None,
    ) -> bool:
        if self.is_area_protected_hub(area_name):
            return False
        eff_now = float(now_utc) if now_utc is not None else self._now_utc()
        self.update_area_safety(
            area_name,
            quarantined_until_utc=eff_now + max(60.0, float(duration_sec)),
            quarantine_reason=str(reason)[:200],
        )
        return True

    def quarantine_room(
        self,
        room_key: str,
        *,
        duration_sec: float = 900.0,
        reason: str = "mauled",
        now_utc: Optional[float] = None,
    ) -> bool:
        if not room_key or self.is_room_protected_service_hub(room_key):
            return False
        eff_now = float(now_utc) if now_utc is not None else self._now_utc()
        self.conn.execute(
            """
            UPDATE rooms
            SET quarantined_until_utc = ?, quarantine_reason = ?
            WHERE room_key = ?
            """,
            (eff_now + max(30.0, float(duration_sec)), str(reason)[:200], room_key),
        )
        self.conn.commit()
        self.invalidate_edges_cache()
        return True

    def is_room_quarantined(self, room_key: Optional[str], *, now_utc: Optional[float] = None) -> bool:
        if not room_key:
            return False
        eff_now = float(now_utc) if now_utc is not None else self._now_utc()
        row = self.conn.execute(
            "SELECT quarantined_until_utc FROM rooms WHERE room_key = ?",
            (room_key,),
        ).fetchone()
        if not row or row["quarantined_until_utc"] is None:
            return False
        return eff_now < float(row["quarantined_until_utc"])

    def mark_room_trap_pocket(self, room_key: str, *, escape_cmd: Optional[str] = None) -> None:
        self.conn.execute(
            "UPDATE rooms SET is_trap_pocket = 1, trap_escape_cmd = COALESCE(?, trap_escape_cmd) WHERE room_key = ?",
            (escape_cmd, room_key),
        )
        self.conn.commit()
        self.invalidate_edges_cache()

    def mark_room_hub(self, room_key: str, is_hub: bool = True) -> None:
        self.conn.execute(
            "UPDATE rooms SET is_hub_room = ? WHERE room_key = ?",
            (1 if is_hub else 0, room_key),
        )
        self.conn.commit()
        self.invalidate_edges_cache()

    def mark_exit_one_way(self, from_room_key: str, direction: str) -> None:
        self.conn.execute(
            "UPDATE room_exits SET one_way = 1 WHERE from_room_key = ? AND direction = ?",
            (from_room_key, direction.strip().lower()),
        )
        self.conn.commit()
        self.invalidate_edges_cache()

    def mark_exit_climb_or_fly(
        self,
        from_room_key: str,
        direction: str,
        *,
        climb_skill: bool = False,
        requires_fly: bool = False,
    ) -> None:
        self.conn.execute(
            """
            UPDATE room_exits
            SET climb_skill = MAX(climb_skill, ?),
                requires_fly = MAX(requires_fly, ?)
            WHERE from_room_key = ? AND direction = ?
            """,
            (1 if climb_skill else 0, 1 if requires_fly else 0, from_room_key, direction.strip().lower()),
        )
        self.conn.commit()
        self.invalidate_edges_cache()

    def record_exit_walked(
        self,
        from_room_key: str,
        direction: str,
        to_room_key: str,
        to_vnum: Optional[int] = None,
        *,
        allow_mismatch_override: bool = False,
    ) -> dict[str, Any]:
        """Record a successful directional move with a 2-step mismatch guard for walked exits."""
        dir_low = direction.strip().lower()
        existing = self.get_room_exit(from_room_key, dir_low)
        walked_cnt = int(existing.get("walked_count") or 0) if existing else 0
        old_to = existing.get("to_room_key") if existing else None

        if (
            not allow_mismatch_override
            and existing
            and walked_cnt > 0
            and old_to
            and old_to != to_room_key
        ):
            pend_to = existing.get("pending_mismatch_to_key")
            pend_cnt = int(existing.get("mismatch_confirm_count") or 0)
            if pend_to == to_room_key and pend_cnt >= 1:
                # 2nd consecutive confirmation of the new destination: rewire safely
                self.upsert_room_exit(
                    from_room_key=from_room_key,
                    direction=dir_low,
                    to_room_key=to_room_key,
                    to_vnum=to_vnum,
                    verified=True,
                    clear_failure=True,
                )
                self.conn.execute(
                    """
                    UPDATE room_exits
                    SET walked_count = walked_count + 1,
                        mismatch_confirm_count = 0,
                        pending_mismatch_to_key = NULL,
                        silent_refusal_count = 0
                    WHERE from_room_key = ? AND direction = ?
                    """,
                    (from_room_key, dir_low),
                )
                self.conn.commit()
                self.invalidate_edges_cache()
                return {
                    "rewired": True,
                    "pending_mismatch": False,
                    "previous_to_key": old_to,
                    "to_room_key": to_room_key,
                    "walked_count": walked_cnt + 1,
                }

            next_pend = (pend_cnt + 1) if pend_to == to_room_key else 1
            self.conn.execute(
                """
                UPDATE room_exits
                SET pending_mismatch_to_key = ?,
                    mismatch_confirm_count = ?
                WHERE from_room_key = ? AND direction = ?
                """,
                (to_room_key, next_pend, from_room_key, dir_low),
            )
            self.conn.commit()
            return {
                "rewired": False,
                "pending_mismatch": True,
                "previous_to_key": old_to,
                "candidate_to_key": to_room_key,
                "confirm_count": next_pend,
                "walked_count": walked_cnt,
            }

        self.upsert_room_exit(
            from_room_key=from_room_key,
            direction=dir_low,
            to_room_key=to_room_key,
            to_vnum=to_vnum,
            verified=True,
            clear_failure=True,
        )
        self.conn.execute(
            """
            UPDATE room_exits
            SET walked_count = COALESCE(walked_count, 0) + 1,
                mismatch_confirm_count = 0,
                pending_mismatch_to_key = NULL,
                silent_refusal_count = 0
            WHERE from_room_key = ? AND direction = ?
            """,
            (from_room_key, dir_low),
        )
        self.conn.commit()
        self.invalidate_edges_cache()
        return {
            "rewired": True,
            "pending_mismatch": False,
            "to_room_key": to_room_key,
            "walked_count": walked_cnt + 1,
        }

    def record_silent_exit_refusal(
        self,
        from_room_key: str,
        direction: str,
        *,
        max_silent_refusals: int = 3,
        now_utc: Optional[float] = None,
    ) -> dict[str, Any]:
        """Track exits that produce no response/room change without immediate permanent blocking."""
        dir_low = direction.strip().lower()
        eff_now = float(now_utc) if now_utc is not None else self._now_utc()
        existing = self.get_room_exit(from_room_key, dir_low)
        walked_cnt = int(existing.get("walked_count") or 0) if existing else 0
        prev_silent = int(existing.get("silent_refusal_count") or 0) if existing else 0
        new_silent = prev_silent + 1

        if new_silent < max(1, int(max_silent_refusals)) or walked_cnt > 0:
            res = self.record_exit_failure(
                from_room_key,
                dir_low,
                ["silent_no_response"],
                fallback_outcome="unknown_failure",
                reason_override="silent_refusal_cooldown",
                keep_blocked_reason_null=(walked_cnt > 0 or new_silent < max(1, int(max_silent_refusals))),
                now_utc=eff_now,
            )
            self.conn.execute(
                "UPDATE room_exits SET silent_refusal_count = ? WHERE from_room_key = ? AND direction = ?",
                (new_silent, from_room_key, dir_low),
            )
            self.conn.commit()
            res["silent_refusal_count"] = new_silent
            res["blocked"] = False
            return res

        res = self.record_exit_failure(
            from_room_key,
            dir_low,
            ["silent_refusal_threshold"],
            fallback_outcome="unknown_failure",
            reason_override="silent_refusal_threshold",
            keep_blocked_reason_null=False,
            now_utc=eff_now,
        )
        self.conn.execute(
            "UPDATE room_exits SET silent_refusal_count = ? WHERE from_room_key = ? AND direction = ?",
            (new_silent, from_room_key, dir_low),
        )
        self.conn.commit()
        res["silent_refusal_count"] = new_silent
        res["blocked"] = True
        return res

    def upsert_discovered_portal(
        self,
        *,
        room_key: str,
        keyword: str,
        enter_command: str,
        dest_room_key: Optional[str] = None,
        dest_area: Optional[str] = None,
        min_level: Optional[int] = None,
        notes: Optional[str] = None,
        verified: bool = False,
        last_used_ts: Optional[float] = None,
    ) -> None:
        now = utc_now_iso()
        self.conn.execute(
            """
            INSERT INTO discovered_portals (
                room_key, keyword, enter_command, dest_room_key, dest_area,
                min_level, notes, verified, last_used_ts, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(room_key, enter_command) DO UPDATE SET
                keyword = excluded.keyword,
                dest_room_key = COALESCE(excluded.dest_room_key, discovered_portals.dest_room_key),
                dest_area = COALESCE(excluded.dest_area, discovered_portals.dest_area),
                min_level = COALESCE(excluded.min_level, discovered_portals.min_level),
                notes = COALESCE(excluded.notes, discovered_portals.notes),
                verified = MAX(discovered_portals.verified, excluded.verified),
                last_used_ts = COALESCE(excluded.last_used_ts, discovered_portals.last_used_ts)
            """,
            (
                room_key,
                keyword.strip().lower(),
                enter_command.strip(),
                dest_room_key,
                dest_area,
                min_level,
                notes,
                1 if verified else 0,
                last_used_ts,
                now,
            ),
        )
        self.conn.commit()

    def get_portals_from(self, room_key: Optional[str] = None) -> list[dict[str, Any]]:
        if room_key:
            rows = self.conn.execute(
                "SELECT * FROM discovered_portals WHERE room_key = ? ORDER BY id ASC",
                (room_key,),
            ).fetchall()
        else:
            rows = self.conn.execute("SELECT * FROM discovered_portals ORDER BY id ASC").fetchall()
        return [dict(r) for r in rows]

    def upsert_discovered_transport(
        self,
        *,
        room_key: str,
        transport_type: str,
        board_command: str,
        transport_name: Optional[str] = None,
        dest_room_key: Optional[str] = None,
        dest_area: Optional[str] = None,
        fare_copper: int = 0,
        wait_cue: Optional[str] = None,
        dock_cue: Optional[str] = None,
        verified: bool = False,
        last_used_ts: Optional[float] = None,
    ) -> None:
        now = utc_now_iso()
        self.conn.execute(
            """
            INSERT INTO discovered_transports (
                room_key, transport_type, transport_name, board_command, dest_room_key,
                dest_area, fare_copper, wait_cue, dock_cue, verified, last_used_ts, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(room_key, board_command) DO UPDATE SET
                transport_type = excluded.transport_type,
                transport_name = COALESCE(excluded.transport_name, discovered_transports.transport_name),
                dest_room_key = COALESCE(excluded.dest_room_key, discovered_transports.dest_room_key),
                dest_area = COALESCE(excluded.dest_area, discovered_transports.dest_area),
                fare_copper = CASE WHEN excluded.fare_copper > 0 THEN excluded.fare_copper ELSE discovered_transports.fare_copper END,
                wait_cue = COALESCE(excluded.wait_cue, discovered_transports.wait_cue),
                dock_cue = COALESCE(excluded.dock_cue, discovered_transports.dock_cue),
                verified = MAX(discovered_transports.verified, excluded.verified),
                last_used_ts = COALESCE(excluded.last_used_ts, discovered_transports.last_used_ts)
            """,
            (
                room_key,
                transport_type.strip().lower(),
                transport_name,
                board_command.strip(),
                dest_room_key,
                dest_area,
                max(0, int(fare_copper)),
                wait_cue,
                dock_cue,
                1 if verified else 0,
                last_used_ts,
                now,
            ),
        )
        self.conn.commit()

    def get_transports_from(self, room_key: Optional[str] = None) -> list[dict[str, Any]]:
        if room_key:
            rows = self.conn.execute(
                "SELECT * FROM discovered_transports WHERE room_key = ? ORDER BY id ASC",
                (room_key,),
            ).fetchall()
        else:
            rows = self.conn.execute("SELECT * FROM discovered_transports ORDER BY id ASC").fetchall()
        return [dict(r) for r in rows]

    def upsert_room_special_trigger(
        self,
        *,
        room_key: str,
        trigger_command: str,
        trigger_type: str = "special",
        hint_text: Optional[str] = None,
        dest_room_key: Optional[str] = None,
        success: Optional[bool] = None,
        last_used_ts: Optional[float] = None,
    ) -> None:
        now = utc_now_iso()
        s_inc = 1 if success is True else 0
        f_inc = 1 if success is False else 0
        self.conn.execute(
            """
            INSERT INTO room_special_triggers (
                room_key, trigger_command, trigger_type, hint_text, dest_room_key,
                success_count, fail_count, last_used_ts, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(room_key, trigger_command) DO UPDATE SET
                trigger_type = COALESCE(excluded.trigger_type, room_special_triggers.trigger_type),
                hint_text = COALESCE(excluded.hint_text, room_special_triggers.hint_text),
                dest_room_key = COALESCE(excluded.dest_room_key, room_special_triggers.dest_room_key),
                success_count = room_special_triggers.success_count + ?,
                fail_count = room_special_triggers.fail_count + ?,
                last_used_ts = COALESCE(excluded.last_used_ts, room_special_triggers.last_used_ts)
            """,
            (
                room_key,
                trigger_command.strip(),
                trigger_type.strip().lower(),
                hint_text,
                dest_room_key,
                s_inc,
                f_inc,
                last_used_ts,
                now,
                s_inc,
                f_inc,
            ),
        )
        self.conn.commit()

    def get_room_special_triggers(self, room_key: str) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM room_special_triggers WHERE room_key = ? ORDER BY id ASC",
            (room_key,),
        ).fetchall()
        return [dict(r) for r in rows]

    def record_gear_swap_history(
        self,
        *,
        slot: str,
        old_item_key: Optional[str],
        new_item_key: Optional[str],
        old_item_name: Optional[str] = None,
        new_item_name: Optional[str] = None,
        outcome: str = "applied",
        reason: Optional[str] = None,
        hitroll_delta: int = 0,
        damroll_delta: int = 0,
        now_utc: Optional[float] = None,
    ) -> int:
        eff_now = float(now_utc) if now_utc is not None else self._now_utc()
        cur = self.conn.execute(
            """
            INSERT INTO gear_swap_history (
                slot, old_item_key, new_item_key, old_item_name, new_item_name,
                outcome, reason, hitroll_delta, damroll_delta, ts_utc, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                slot.strip().lower(),
                old_item_key,
                new_item_key,
                old_item_name,
                new_item_name,
                outcome.strip().lower(),
                reason,
                int(hitroll_delta),
                int(damroll_delta),
                eff_now,
                utc_now_iso(),
            ),
        )
        self.conn.commit()
        return int(cur.lastrowid)

    def is_gear_swap_blocked_by_loop(
        self,
        slot: str,
        old_item_key: Optional[str],
        new_item_key: Optional[str],
        *,
        window_sec: float = 3600.0,
        max_oscillations: int = 2,
        now_utc: Optional[float] = None,
    ) -> bool:
        """Detect A<->B ping-pong swaps or prior rolled-back transitions on the same slot."""
        eff_now = float(now_utc) if now_utc is not None else self._now_utc()
        cutoff = eff_now - max(60.0, float(window_sec))
        rows = self.conn.execute(
            """
            SELECT old_item_key, new_item_key, outcome
            FROM gear_swap_history
            WHERE LOWER(slot) = LOWER(?) AND ts_utc >= ?
            ORDER BY ts_utc DESC, id DESC
            LIMIT 20
            """,
            (slot, cutoff),
        ).fetchall()
        pair = {str(old_item_key or ""), str(new_item_key or "")}
        pair_count = 0
        for r in rows:
            o_k = str(r["old_item_key"] or "")
            n_k = str(r["new_item_key"] or "")
            out_s = str(r["outcome"] or "").lower()
            if out_s == "rolled_back" and o_k == str(old_item_key or "") and n_k == str(new_item_key or ""):
                return True
            if new_item_key and old_item_key and {o_k, n_k} == pair:
                pair_count += 1
        return pair_count >= int(max_oscillations)

    def update_mob_combat_history(
        self,
        mob_name: str,
        *,
        wins_delta: int = 0,
        flees_delta: int = 0,
        deaths_delta: int = 0,
        mauled_delta: int = 0,
        kill_level: Optional[int] = None,
        now_utc: Optional[float] = None,
    ) -> None:
        clean_name = clean_mob_presence_name(mob_name) or str(mob_name or "").strip()
        if not clean_name or is_non_mob_entity(clean_name):
            return
        self.upsert_mob(name=clean_name)
        eff_now = float(now_utc) if now_utc is not None else self._now_utc()
        self.conn.execute(
            """
            UPDATE mobs
            SET wins_count = COALESCE(wins_count, 0) + ?,
                flees_count = COALESCE(flees_count, 0) + ?,
                deaths_count = COALESCE(deaths_count, 0) + ?,
                mauled_count = COALESCE(mauled_count, 0) + ?,
                last_mauled_ts = CASE WHEN ? > 0 THEN ? ELSE last_mauled_ts END,
                kill_level = COALESCE(?, kill_level),
                last_seen = ?
            WHERE LOWER(name) = LOWER(?)
            """,
            (
                max(0, int(wins_delta)),
                max(0, int(flees_delta)),
                max(0, int(deaths_delta)),
                max(0, int(mauled_delta)),
                int(mauled_delta),
                eff_now,
                kill_level,
                utc_now_iso(),
                clean_name,
            ),
        )
        self.conn.commit()

    # ------------------------------------------------------------------
    # Autonomous Verification Ledger & Run Persistence
    # ------------------------------------------------------------------
    def start_verification_run(
        self,
        run_id: str,
        *,
        mode: str = "autonomous_live",
        char_name: Optional[str] = None,
        char_level: Optional[int] = None,
        transport_mode: Optional[str] = None,
    ) -> dict[str, Any]:
        now_iso = utc_now_iso()
        self.conn.execute(
            """
            INSERT INTO verification_runs (
                run_id, status, mode, started_at, char_name, char_level,
                transport_mode, current_test_id, summary_json, updated_at
            ) VALUES (?, 'running', ?, ?, ?, ?, ?, NULL, '{}', ?)
            ON CONFLICT(run_id) DO UPDATE SET
                status = 'running',
                mode = excluded.mode,
                char_name = COALESCE(excluded.char_name, verification_runs.char_name),
                char_level = COALESCE(excluded.char_level, verification_runs.char_level),
                transport_mode = COALESCE(excluded.transport_mode, verification_runs.transport_mode),
                updated_at = excluded.updated_at
            """,
            (run_id, mode, now_iso, char_name, char_level, transport_mode, now_iso),
        )
        self.conn.commit()
        return self.get_verification_run(run_id) or {"run_id": run_id, "status": "running", "mode": mode}

    def update_verification_run(
        self,
        run_id: str,
        *,
        status: Optional[str] = None,
        char_name: Optional[str] = None,
        char_level: Optional[int] = None,
        transport_mode: Optional[str] = None,
        current_test_id: Optional[str] = None,
        clear_current_test: bool = False,
        summary: Optional[dict[str, Any]] = None,
        report_path: Optional[str] = None,
        ended: bool = False,
    ) -> None:
        existing = self.get_verification_run(run_id)
        if existing is None:
            return
        now_iso = utc_now_iso()
        new_status = status if status is not None else existing["status"]
        new_char = char_name if char_name is not None else existing.get("char_name")
        new_lvl = char_level if char_level is not None else existing.get("char_level")
        new_tr = transport_mode if transport_mode is not None else existing.get("transport_mode")
        if clear_current_test:
            new_cur = None
        elif current_test_id is not None:
            new_cur = current_test_id
        else:
            new_cur = existing.get("current_test_id")
        new_summary = json.dumps(summary) if summary is not None else existing.get("summary_json", "{}")
        new_report = report_path if report_path is not None else existing.get("report_path")
        new_ended = now_iso if ended else existing.get("ended_at")
        self.conn.execute(
            """
            UPDATE verification_runs
            SET status = ?, char_name = ?, char_level = ?, transport_mode = ?,
                current_test_id = ?, summary_json = ?, report_path = ?,
                ended_at = ?, updated_at = ?
            WHERE run_id = ?
            """,
            (
                new_status,
                new_char,
                new_lvl,
                new_tr,
                new_cur,
                new_summary,
                new_report,
                new_ended,
                now_iso,
                run_id,
            ),
        )
        self.conn.commit()

    def get_verification_run(self, run_id: str) -> Optional[dict[str, Any]]:
        row = self.conn.execute(
            "SELECT * FROM verification_runs WHERE run_id = ? LIMIT 1",
            (run_id,),
        ).fetchone()
        if not row:
            return None
        d = dict(row)
        d["summary"] = self._json_load_obj(d.get("summary_json"), {})
        return d

    def get_latest_verification_run(self) -> Optional[dict[str, Any]]:
        row = self.conn.execute(
            "SELECT * FROM verification_runs ORDER BY rowid DESC LIMIT 1"
        ).fetchone()
        if not row:
            return None
        d = dict(row)
        d["summary"] = self._json_load_obj(d.get("summary_json"), {})
        return d

    def ensure_verification_test_registered(
        self,
        *,
        test_id: str,
        suite: str,
        title: str,
        risk_level: str,
        execution_mode: str,
        prerequisites: Optional[list[str]] = None,
    ) -> None:
        now_iso = utc_now_iso()
        prereq_json = json.dumps(list(prerequisites or []))
        self.conn.execute(
            """
            INSERT INTO verification_ledger (
                test_id, suite, title, risk_level, execution_mode, status,
                prerequisites_json, updated_at
            ) VALUES (?, ?, ?, ?, ?, 'NOT_TESTED', ?, ?)
            ON CONFLICT(test_id) DO UPDATE SET
                suite = excluded.suite,
                title = excluded.title,
                risk_level = excluded.risk_level,
                execution_mode = excluded.execution_mode,
                prerequisites_json = excluded.prerequisites_json,
                updated_at = excluded.updated_at
            """,
            (test_id, suite, title, risk_level, execution_mode, prereq_json, now_iso),
        )
        self.conn.commit()

    def upsert_verification_result(
        self,
        *,
        test_id: str,
        suite: str,
        title: str,
        risk_level: str,
        execution_mode: str,
        status: str,
        run_id: Optional[str] = None,
        confidence: float = 0.0,
        evidence_summary: str = "",
        evidence: Optional[dict[str, Any]] = None,
        missing_requirement: Optional[str] = None,
        prerequisites: Optional[list[str]] = None,
        char_name: Optional[str] = None,
        char_level: Optional[int] = None,
        room_key: Optional[str] = None,
        started_at: Optional[str] = None,
        count_attempt: bool = True,
    ) -> None:
        norm_status = str(status or "NOT_TESTED").strip().upper().replace(" ", "_")
        if norm_status not in ("PASS", "PARTIAL", "FAIL", "BLOCKED", "NOT_TESTED"):
            norm_status = "PARTIAL"
        now_iso = utc_now_iso()
        existing = self.get_verification_entry(test_id)
        prev_attempts = int(existing["attempts"]) if existing else 0
        prev_pass = int(existing["pass_count"]) if existing else 0
        prev_fail = int(existing["fail_count"]) if existing else 0
        attempts = prev_attempts + (1 if count_attempt and norm_status != "NOT_TESTED" else 0)
        pass_count = prev_pass + (1 if count_attempt and norm_status == "PASS" else 0)
        fail_count = prev_fail + (1 if count_attempt and norm_status == "FAIL" else 0)
        ev_json = json.dumps(evidence if evidence is not None else {})
        prereq_json = json.dumps(list(prerequisites or []))
        conf_val = max(0.0, min(1.0, float(confidence)))
        self.conn.execute(
            """
            INSERT INTO verification_ledger (
                test_id, suite, title, risk_level, execution_mode, status,
                last_run_id, attempts, pass_count, fail_count, confidence,
                evidence_summary, evidence_json, missing_requirement,
                prerequisites_json, last_char_name, last_char_level,
                last_room_key, last_started_at, last_completed_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(test_id) DO UPDATE SET
                suite = excluded.suite,
                title = excluded.title,
                risk_level = excluded.risk_level,
                execution_mode = excluded.execution_mode,
                status = excluded.status,
                last_run_id = excluded.last_run_id,
                attempts = excluded.attempts,
                pass_count = excluded.pass_count,
                fail_count = excluded.fail_count,
                confidence = excluded.confidence,
                evidence_summary = excluded.evidence_summary,
                evidence_json = excluded.evidence_json,
                missing_requirement = excluded.missing_requirement,
                prerequisites_json = excluded.prerequisites_json,
                last_char_name = COALESCE(excluded.last_char_name, verification_ledger.last_char_name),
                last_char_level = COALESCE(excluded.last_char_level, verification_ledger.last_char_level),
                last_room_key = COALESCE(excluded.last_room_key, verification_ledger.last_room_key),
                last_started_at = COALESCE(excluded.last_started_at, verification_ledger.last_started_at),
                last_completed_at = excluded.last_completed_at,
                updated_at = excluded.updated_at
            """,
            (
                test_id,
                suite,
                title,
                risk_level,
                execution_mode,
                norm_status,
                run_id,
                attempts,
                pass_count,
                fail_count,
                conf_val,
                evidence_summary[:600],
                ev_json,
                (missing_requirement[:400] if missing_requirement else None),
                prereq_json,
                char_name,
                char_level,
                room_key,
                started_at or now_iso,
                now_iso if norm_status != "NOT_TESTED" else None,
                now_iso,
            ),
        )
        self.conn.commit()

    def get_verification_entry(self, test_id: str) -> Optional[dict[str, Any]]:
        row = self.conn.execute(
            "SELECT * FROM verification_ledger WHERE test_id = ? LIMIT 1",
            (test_id,),
        ).fetchone()
        if not row:
            return None
        d = dict(row)
        d["evidence"] = self._json_load_obj(d.get("evidence_json"), {})
        d["prerequisites"] = self._json_load_obj(d.get("prerequisites_json"), [])
        return d

    def get_verification_ledger(
        self,
        *,
        suite: Optional[str] = None,
        status: Optional[str] = None,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if suite:
            clauses.append("suite = ?")
            params.append(suite)
        if status:
            clauses.append("status = ?")
            params.append(status.upper().replace(" ", "_"))
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = self.conn.execute(
            f"SELECT * FROM verification_ledger {where} ORDER BY rowid ASC",
            tuple(params),
        ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            d["evidence"] = self._json_load_obj(d.get("evidence_json"), {})
            d["prerequisites"] = self._json_load_obj(d.get("prerequisites_json"), [])
            out.append(d)
        return out

    # ------------------------------------------------------------------
    # Live-Data Intelligence, Decision Traces & Autonomous Diagnosis CRUD
    # ------------------------------------------------------------------
    def _validate_diag_provenance(self, provenance: str) -> str:
        norm = str(provenance or "").strip().lower()
        if norm not in LIVE_DIAG_PROVENANCES:
            raise ValueError(
                f"Invalid provenance {provenance!r}; expected one of {sorted(LIVE_DIAG_PROVENANCES)}"
            )
        return norm

    def record_decision_trace(
        self,
        *,
        trace_id: str,
        session_id: str,
        capture_id: Optional[str],
        seq: int,
        started_at: str,
        ended_at: str,
        duration_ms: float,
        originating_objective: str,
        planner_task: str,
        planner_reason: str,
        planner_target: Optional[str],
        modules_involved: list[str],
        active_method: str,
        command: str,
        command_norm: str,
        cooldown_key: str,
        gate_outcome: str,
        failure_reason: Optional[str],
        redundant_blocked: bool,
        new_info_expected: bool,
        new_info_reason: str,
        pre_state: dict[str, Any],
        post_state: dict[str, Any],
        state_changed: bool,
        response_lines: list[str],
        response_hash: str,
        raw_event_seq_start: Optional[int],
        raw_event_seq_end: Optional[int],
        provenance: str = "observed",
    ) -> str:
        prov = self._validate_diag_provenance(provenance)
        self.conn.execute(
            """
            INSERT OR REPLACE INTO decision_traces (
                trace_id, session_id, capture_id, seq, started_at, ended_at, duration_ms,
                originating_objective, planner_task, planner_reason, planner_target,
                modules_involved_json, active_method, command, command_norm, cooldown_key,
                gate_outcome, failure_reason, redundant_blocked, new_info_expected,
                new_info_reason, pre_state_json, post_state_json, state_changed,
                response_lines_json, response_hash, raw_event_seq_start, raw_event_seq_end,
                provenance
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                trace_id,
                session_id,
                capture_id,
                int(seq),
                started_at,
                ended_at,
                float(duration_ms),
                str(originating_objective)[:200],
                str(planner_task)[:100],
                str(planner_reason)[:400],
                (str(planner_target)[:160] if planner_target is not None else None),
                json.dumps(modules_involved, ensure_ascii=False),
                str(active_method)[:160],
                str(command)[:240],
                str(command_norm)[:240],
                str(cooldown_key)[:160],
                str(gate_outcome)[:64],
                (str(failure_reason)[:400] if failure_reason is not None else None),
                1 if redundant_blocked else 0,
                1 if new_info_expected else 0,
                str(new_info_reason)[:400],
                json.dumps(pre_state, default=str, ensure_ascii=False),
                json.dumps(post_state, default=str, ensure_ascii=False),
                1 if state_changed else 0,
                json.dumps(response_lines, ensure_ascii=False),
                str(response_hash)[:64],
                raw_event_seq_start,
                raw_event_seq_end,
                prov,
            ),
        )
        self.conn.commit()
        return trace_id

    def list_decision_traces(
        self,
        *,
        session_id: Optional[str] = None,
        command_norm: Optional[str] = None,
        gate_outcome: Optional[str] = None,
        provenance: Optional[str] = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if session_id:
            clauses.append("session_id = ?")
            params.append(session_id)
        if command_norm:
            clauses.append("command_norm = ?")
            params.append(command_norm.strip().lower())
        if gate_outcome:
            clauses.append("gate_outcome = ?")
            params.append(gate_outcome)
        if provenance:
            clauses.append("provenance = ?")
            params.append(self._validate_diag_provenance(provenance))
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(max(1, int(limit)))
        rows = self.conn.execute(
            f"SELECT * FROM decision_traces {where} ORDER BY rowid DESC LIMIT ?",
            tuple(params),
        ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            d["modules_involved"] = self._json_load_obj(d.get("modules_involved_json"), [])
            d["pre_state"] = self._json_load_obj(d.get("pre_state_json"), {})
            d["post_state"] = self._json_load_obj(d.get("post_state_json"), {})
            d["response_lines"] = self._json_load_obj(d.get("response_lines_json"), [])
            d["redundant_blocked"] = bool(d.get("redundant_blocked"))
            d["new_info_expected"] = bool(d.get("new_info_expected"))
            d["state_changed"] = bool(d.get("state_changed"))
            out.append(d)
        return out

    def upsert_autonomous_diagnosis(
        self,
        *,
        fingerprint: str,
        category: str,
        severity: str,
        provenance: str,
        summary: str,
        decision_reconstruction: str,
        root_cause: str,
        responsible_module: str,
        responsible_symbol: str,
        responsible_line_hint: Optional[int],
        recommended_action: str,
        alternative_action: str,
        trace_id: Optional[str] = None,
        evidence: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        prov = self._validate_diag_provenance(provenance)
        now_iso = self._now_utc_iso() if hasattr(self, "_now_utc_iso") else utc_now_iso()
        existing = self.conn.execute(
            "SELECT * FROM autonomous_diagnoses WHERE fingerprint = ? LIMIT 1",
            (fingerprint,),
        ).fetchone()
        if existing:
            prev = dict(existing)
            samples = self._json_load_obj(prev.get("sample_trace_ids_json"), [])
            if trace_id and trace_id not in samples:
                samples.append(trace_id)
                samples = samples[-10:]
            new_count = int(prev.get("recurrence_count") or 1) + 1
            prev_status = str(prev.get("status") or "open")
            next_status = "open" if prev_status in ("live_verified", "resolved") else prev_status
            # Never downgrade an 'observed' diagnosis provenance to 'simulated'
            eff_prov = "observed" if (prev.get("provenance") == "observed" or prov == "observed") else prov
            self.conn.execute(
                """
                UPDATE autonomous_diagnoses
                SET severity = ?,
                    status = ?,
                    provenance = ?,
                    summary = ?,
                    decision_reconstruction = ?,
                    root_cause = ?,
                    responsible_module = ?,
                    responsible_symbol = ?,
                    responsible_line_hint = COALESCE(?, responsible_line_hint),
                    recommended_action = ?,
                    alternative_action = ?,
                    recurrence_count = ?,
                    last_seen_at = ?,
                    last_trace_id = COALESCE(?, last_trace_id),
                    sample_trace_ids_json = ?,
                    evidence_json = ?,
                    updated_at = ?
                WHERE fingerprint = ?
                """,
                (
                    severity,
                    next_status,
                    eff_prov,
                    summary[:300],
                    decision_reconstruction[:1200],
                    root_cause[:800],
                    responsible_module[:200],
                    responsible_symbol[:200],
                    responsible_line_hint,
                    recommended_action[:500],
                    alternative_action[:160],
                    new_count,
                    now_iso,
                    trace_id,
                    json.dumps(samples, ensure_ascii=False),
                    json.dumps(evidence or {}, default=str, ensure_ascii=False),
                    now_iso,
                    fingerprint,
                ),
            )
            self.conn.commit()
            row = self.get_autonomous_diagnosis(str(prev["diagnosis_id"]))
            assert row is not None
            return row

        diag_id = f"diag_{fingerprint[:10]}_{int(time.time() * 1000) % 100000:05d}"
        samples = [trace_id] if trace_id else []
        self.conn.execute(
            """
            INSERT INTO autonomous_diagnoses (
                diagnosis_id, fingerprint, category, severity, status, provenance,
                summary, decision_reconstruction, root_cause, responsible_module,
                responsible_symbol, responsible_line_hint, recommended_action,
                alternative_action, recurrence_count, first_seen_at, last_seen_at,
                last_trace_id, sample_trace_ids_json, evidence_json, updated_at
            ) VALUES (?, ?, ?, ?, 'open', ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?, ?, ?)
            """,
            (
                diag_id,
                fingerprint,
                category[:64],
                severity[:24],
                prov,
                summary[:300],
                decision_reconstruction[:1200],
                root_cause[:800],
                responsible_module[:200],
                responsible_symbol[:200],
                responsible_line_hint,
                recommended_action[:500],
                alternative_action[:160],
                now_iso,
                now_iso,
                trace_id,
                json.dumps(samples, ensure_ascii=False),
                json.dumps(evidence or {}, default=str, ensure_ascii=False),
                now_iso,
            ),
        )
        self.conn.commit()
        row = self.get_autonomous_diagnosis(diag_id)
        assert row is not None
        return row

    def get_autonomous_diagnosis(self, diagnosis_id: str) -> Optional[dict[str, Any]]:
        row = self.conn.execute(
            "SELECT * FROM autonomous_diagnoses WHERE diagnosis_id = ? LIMIT 1",
            (diagnosis_id,),
        ).fetchone()
        if not row:
            return None
        d = dict(row)
        d["sample_trace_ids"] = self._json_load_obj(d.get("sample_trace_ids_json"), [])
        d["evidence"] = self._json_load_obj(d.get("evidence_json"), {})
        return d

    def list_autonomous_diagnoses(
        self,
        *,
        category: Optional[str] = None,
        status: Optional[str] = None,
        provenance: Optional[str] = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if category:
            clauses.append("category = ?")
            params.append(category)
        if status:
            clauses.append("status = ?")
            params.append(status)
        if provenance:
            clauses.append("provenance = ?")
            params.append(self._validate_diag_provenance(provenance))
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(max(1, int(limit)))
        rows = self.conn.execute(
            f"SELECT * FROM autonomous_diagnoses {where} ORDER BY recurrence_count DESC, last_seen_at DESC LIMIT ?",
            tuple(params),
        ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            d["sample_trace_ids"] = self._json_load_obj(d.get("sample_trace_ids_json"), [])
            d["evidence"] = self._json_load_obj(d.get("evidence_json"), {})
            out.append(d)
        return out

    def update_diagnosis_status(self, diagnosis_id: str, status: str) -> None:
        now_iso = self._now_utc_iso() if hasattr(self, "_now_utc_iso") else utc_now_iso()
        self.conn.execute(
            "UPDATE autonomous_diagnoses SET status = ?, updated_at = ? WHERE diagnosis_id = ?",
            (str(status)[:40], now_iso, diagnosis_id),
        )
        self.conn.commit()

    def create_remediation_record(
        self,
        *,
        remediation_id: str,
        diagnosis_id: str,
        fingerprint: str,
        target_module: str,
        target_symbol: str,
        change_kind: str,
        description: str,
        patch_summary: str,
        status: str = "proposed",
        provenance: str = "inferred",
    ) -> dict[str, Any]:
        prov = self._validate_diag_provenance(provenance)
        now_iso = self._now_utc_iso() if hasattr(self, "_now_utc_iso") else utc_now_iso()
        self.conn.execute(
            """
            INSERT INTO remediation_records (
                remediation_id, diagnosis_id, fingerprint, target_module, target_symbol,
                change_kind, description, status, patch_summary, provenance, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                remediation_id,
                diagnosis_id,
                fingerprint,
                target_module[:200],
                target_symbol[:200],
                change_kind[:40],
                description[:600],
                status[:40],
                patch_summary[:800],
                prov,
                now_iso,
                now_iso,
            ),
        )
        self.conn.commit()
        rec = self.get_remediation_record(remediation_id)
        assert rec is not None
        return rec

    def update_remediation_record(
        self,
        remediation_id: str,
        *,
        status: Optional[str] = None,
        authorized_by: Optional[str] = None,
        authorization_scope: Optional[str] = None,
        active_paths_snapshot: Optional[list[str]] = None,
        backup_path: Optional[str] = None,
        patch_summary: Optional[str] = None,
        diff_sha256: Optional[str] = None,
        restart_required: Optional[bool] = None,
        restart_completed_at: Optional[str] = None,
        regression_result: Optional[dict[str, Any]] = None,
        live_verification_result: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        sets: list[str] = []
        params: list[Any] = []
        if status is not None:
            sets.append("status = ?")
            params.append(str(status)[:40])
        if authorized_by is not None:
            sets.append("authorized_by = ?")
            params.append(str(authorized_by)[:120])
        if authorization_scope is not None:
            sets.append("authorization_scope = ?")
            params.append(str(authorization_scope)[:120])
        if active_paths_snapshot is not None:
            sets.append("active_paths_snapshot_json = ?")
            params.append(json.dumps(active_paths_snapshot, ensure_ascii=False))
        if backup_path is not None:
            sets.append("backup_path = ?")
            params.append(str(backup_path)[:400])
        if patch_summary is not None:
            sets.append("patch_summary = ?")
            params.append(str(patch_summary)[:800])
        if diff_sha256 is not None:
            sets.append("diff_sha256 = ?")
            params.append(str(diff_sha256)[:128])
        if restart_required is not None:
            sets.append("restart_required = ?")
            params.append(1 if restart_required else 0)
        if restart_completed_at is not None:
            sets.append("restart_completed_at = ?")
            params.append(str(restart_completed_at))
        if regression_result is not None:
            sets.append("regression_result_json = ?")
            params.append(json.dumps(regression_result, default=str, ensure_ascii=False))
        if live_verification_result is not None:
            sets.append("live_verification_result_json = ?")
            params.append(json.dumps(live_verification_result, default=str, ensure_ascii=False))
        now_iso = self._now_utc_iso() if hasattr(self, "_now_utc_iso") else utc_now_iso()
        sets.append("updated_at = ?")
        params.append(now_iso)
        params.append(remediation_id)
        self.conn.execute(
            f"UPDATE remediation_records SET {', '.join(sets)} WHERE remediation_id = ?",
            tuple(params),
        )
        self.conn.commit()
        rec = self.get_remediation_record(remediation_id)
        if rec is None:
            raise ValueError(f"Unknown remediation_id: {remediation_id}")
        return rec

    def get_remediation_record(self, remediation_id: str) -> Optional[dict[str, Any]]:
        row = self.conn.execute(
            "SELECT * FROM remediation_records WHERE remediation_id = ? LIMIT 1",
            (remediation_id,),
        ).fetchone()
        if not row:
            return None
        d = dict(row)
        d["active_paths_snapshot"] = self._json_load_obj(d.get("active_paths_snapshot_json"), [])
        d["regression_result"] = self._json_load_obj(d.get("regression_result_json"), {})
        d["live_verification_result"] = self._json_load_obj(d.get("live_verification_result_json"), {})
        d["restart_required"] = bool(d.get("restart_required"))
        return d

    def list_remediation_records(
        self,
        *,
        statuses: Optional[list[str]] = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if statuses:
            ph = ",".join("?" for _ in statuses)
            clauses.append(f"status IN ({ph})")
            params.extend(statuses)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(max(1, int(limit)))
        rows = self.conn.execute(
            f"SELECT * FROM remediation_records {where} ORDER BY updated_at DESC LIMIT ?",
            tuple(params),
        ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            d["active_paths_snapshot"] = self._json_load_obj(d.get("active_paths_snapshot_json"), [])
            d["regression_result"] = self._json_load_obj(d.get("regression_result_json"), {})
            d["live_verification_result"] = self._json_load_obj(d.get("live_verification_result_json"), {})
            d["restart_required"] = bool(d.get("restart_required"))
            out.append(d)
        return out

    def record_diagnosis_verification(
        self,
        *,
        diagnosis_id: str,
        remediation_id: Optional[str],
        evidence_source: str,
        provenance: str,
        outcome: str,
        reason: str = "",
        trace_id: Optional[str] = None,
        capture_id: Optional[str] = None,
        evidence: Optional[dict[str, Any]] = None,
    ) -> int:
        if evidence_source not in LIVE_DIAG_EVIDENCE_SOURCES:
            raise ValueError(f"Invalid evidence_source {evidence_source!r}")
        prov = self._validate_diag_provenance(provenance)
        out_norm = str(outcome or "").strip().lower()
        if out_norm not in _VALID_DIAG_VERIF_OUTCOMES:
            raise ValueError(f"Invalid verification outcome {outcome!r}")
        if out_norm == "live_verified" and (evidence_source not in LIVE_EVIDENCE_SOURCES or prov != "observed"):
            raise ValueError(
                "Database guard refused `live_verified` without live MUD evidence_source and provenance='observed'"
            )
        now_iso = self._now_utc_iso() if hasattr(self, "_now_utc_iso") else utc_now_iso()
        cur = self.conn.execute(
            """
            INSERT INTO diagnosis_verification_log (
                diagnosis_id, remediation_id, evidence_source, provenance, outcome,
                reason, trace_id, capture_id, evidence_json, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                diagnosis_id,
                remediation_id,
                evidence_source,
                prov,
                out_norm,
                str(reason)[:500],
                trace_id,
                capture_id,
                json.dumps(evidence or {}, default=str, ensure_ascii=False),
                now_iso,
            ),
        )
        self.conn.commit()
        return int(cur.lastrowid or 0)

    def list_diagnosis_verifications(self, diagnosis_id: str, limit: int = 50) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM diagnosis_verification_log WHERE diagnosis_id = ? ORDER BY id DESC LIMIT ?",
            (diagnosis_id, max(1, int(limit))),
        ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            d["evidence"] = self._json_load_obj(d.get("evidence_json"), {})
            out.append(d)
        return out

    def get_live_intelligence_summary(self) -> dict[str, Any]:
        traces_by_prov = {
            str(r["provenance"]): int(r["c"])
            for r in self.conn.execute("SELECT provenance, COUNT(*) AS c FROM decision_traces GROUP BY provenance").fetchall()
        }
        redundant_blocked = int(
            self.conn.execute("SELECT COUNT(*) AS c FROM decision_traces WHERE redundant_blocked = 1").fetchone()["c"]
        )
        diag_by_status = {
            str(r["status"]): int(r["c"])
            for r in self.conn.execute("SELECT status, COUNT(*) AS c FROM autonomous_diagnoses GROUP BY status").fetchall()
        }
        diag_by_prov = {
            str(r["provenance"]): int(r["c"])
            for r in self.conn.execute("SELECT provenance, COUNT(*) AS c FROM autonomous_diagnoses GROUP BY provenance").fetchall()
        }
        diag_by_cat = {
            str(r["category"]): int(r["c"])
            for r in self.conn.execute("SELECT category, SUM(recurrence_count) AS c FROM autonomous_diagnoses GROUP BY category").fetchall()
        }
        rem_by_status = {
            str(r["status"]): int(r["c"])
            for r in self.conn.execute("SELECT status, COUNT(*) AS c FROM remediation_records GROUP BY status").fetchall()
        }
        verif_by_outcome = {
            str(r["outcome"]): int(r["c"])
            for r in self.conn.execute("SELECT outcome, COUNT(*) AS c FROM diagnosis_verification_log GROUP BY outcome").fetchall()
        }
        return {
            "traces_total": sum(traces_by_prov.values()),
            "traces_by_provenance": traces_by_prov,
            "redundant_commands_blocked": redundant_blocked,
            "diagnoses_total": sum(diag_by_status.values()),
            "diagnoses_by_status": diag_by_status,
            "diagnoses_by_provenance": diag_by_prov,
            "diagnosis_occurrences_by_category": diag_by_cat,
            "remediations_by_status": rem_by_status,
            "verifications_by_outcome": verif_by_outcome,
        }

    # ------------------------------------------------------------------
    # Exhaustive HLIST manifest, immutable archive & world intelligence
    # ------------------------------------------------------------------
    def start_hlist_crawl_run(
        self,
        run_id: str,
        *,
        source_command: str = "hlist 0 100",
        expected_total: int = 0,
        char_name: Optional[str] = None,
        char_level: Optional[int] = None,
        notes: str = "",
    ) -> str:
        now = utc_now_iso()
        self.conn.execute(
            """
            INSERT INTO hlist_crawl_runs (
                run_id, source_command, expected_total, status, char_name, char_level, started_at, notes
            ) VALUES (?, ?, ?, 'running', ?, ?, ?, ?)
            ON CONFLICT(run_id) DO UPDATE SET
                expected_total = MAX(hlist_crawl_runs.expected_total, excluded.expected_total),
                status = 'running',
                notes = CASE WHEN excluded.notes != '' THEN excluded.notes ELSE hlist_crawl_runs.notes END
            """,
            (run_id, source_command, int(expected_total or 0), char_name, char_level, now, notes),
        )
        self.conn.commit()
        return run_id

    def update_hlist_crawl_run(
        self,
        run_id: str,
        *,
        expected_total: Optional[int] = None,
        status: Optional[str] = None,
        notes: Optional[str] = None,
        completed: bool = False,
    ) -> None:
        counts = {
            str(r["status"]): int(r["c"])
            for r in self.conn.execute(
                "SELECT status, COUNT(*) AS c FROM hlist_manifest GROUP BY status"
            ).fetchall()
        }
        manifest_total = sum(counts.values())
        row = self.conn.execute(
            "SELECT expected_total, status, notes FROM hlist_crawl_runs WHERE run_id = ?",
            (run_id,),
        ).fetchone()
        prev_exp = int(row["expected_total"]) if row else 0
        eff_exp = max(prev_exp, manifest_total, int(expected_total or 0))
        pending = counts.get("pending", 0) + counts.get("retry_scheduled", 0)
        failed = counts.get("failed", 0)
        captured = counts.get("captured", 0)
        refused = counts.get("refused", 0)
        imm = counts.get("immortal_only", 0)
        if status is None:
            status = "complete" if (eff_exp > 0 and pending == 0 and failed == 0 and (captured + refused + imm) >= eff_exp) else (row["status"] if row else "running")
        completed_at = utc_now_iso() if (completed or status == "complete") else None
        self.conn.execute(
            """
            UPDATE hlist_crawl_runs
            SET expected_total = ?,
                captured_count = ?,
                refused_count = ?,
                immortal_only_count = ?,
                failed_count = ?,
                pending_count = ?,
                status = ?,
                notes = COALESCE(?, notes),
                completed_at = COALESCE(?, completed_at)
            WHERE run_id = ?
            """,
            (eff_exp, captured, refused, imm, failed, pending, status, notes, completed_at, run_id),
        )
        self.conn.commit()

    def upsert_hlist_manifest_entry(
        self,
        primary_keyword: str,
        *,
        min_level: int = 0,
        aliases: Optional[list[str]] = None,
        keywords_raw: str = "",
        hlist_level_seen: Optional[int] = None,
        hlist_run_id: Optional[str] = None,
        source_command: str = "hlist 0 100",
        max_attempts: int = 4,
    ) -> None:
        kw = primary_keyword.strip().upper()
        if not kw:
            return
        now = utc_now_iso()
        alias_list = [str(a).strip().upper() for a in (aliases or [kw]) if str(a).strip()]
        if kw not in alias_list:
            alias_list.insert(0, kw)
        self.conn.execute(
            """
            INSERT INTO hlist_manifest (
                primary_keyword, min_level, hlist_level_seen, aliases_json, keywords_raw,
                status, attempts, max_attempts, first_seen_at, hlist_run_id, source_command
            ) VALUES (?, ?, ?, ?, ?, 'pending', 0, ?, ?, ?, ?)
            ON CONFLICT(primary_keyword) DO UPDATE SET
                min_level = MIN(hlist_manifest.min_level, excluded.min_level),
                hlist_level_seen = COALESCE(excluded.hlist_level_seen, hlist_manifest.hlist_level_seen),
                aliases_json = CASE
                    WHEN LENGTH(excluded.aliases_json) > LENGTH(hlist_manifest.aliases_json)
                    THEN excluded.aliases_json ELSE hlist_manifest.aliases_json END,
                keywords_raw = CASE
                    WHEN LENGTH(excluded.keywords_raw) > LENGTH(hlist_manifest.keywords_raw)
                    THEN excluded.keywords_raw ELSE hlist_manifest.keywords_raw END,
                hlist_run_id = COALESCE(excluded.hlist_run_id, hlist_manifest.hlist_run_id)
            """,
            (
                kw,
                int(min_level or 0),
                hlist_level_seen,
                json.dumps(alias_list),
                keywords_raw or kw,
                max(1, int(max_attempts)),
                now,
                hlist_run_id,
                source_command,
            ),
        )
        self.conn.commit()

    def update_hlist_manifest_status(
        self,
        primary_keyword: str,
        status: str,
        *,
        body_sha256: Optional[str] = None,
        last_error: Optional[str] = None,
        next_retry_at: Optional[float] = None,
        increment_attempt: bool = False,
    ) -> None:
        kw = primary_keyword.strip().upper()
        if not kw:
            return
        if status not in _VALID_HLIST_STATUSES:
            raise ValueError(f"Invalid hlist manifest status: {status}")
        now = utc_now_iso()
        inc = 1 if increment_attempt else 0
        captured_at = now if status == "captured" else None
        self.conn.execute(
            """
            INSERT INTO hlist_manifest (
                primary_keyword, min_level, aliases_json, keywords_raw, status, attempts,
                last_error, next_retry_at, body_sha256, first_seen_at, last_attempt_at, captured_at
            ) VALUES (?, 0, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(primary_keyword) DO UPDATE SET
                status = CASE
                    WHEN hlist_manifest.status = 'captured' AND excluded.status != 'captured'
                    THEN 'captured' ELSE excluded.status END,
                attempts = hlist_manifest.attempts + ?,
                last_error = CASE
                    WHEN excluded.status = 'captured' THEN NULL ELSE excluded.last_error END,
                next_retry_at = CASE
                    WHEN excluded.status = 'retry_scheduled' THEN excluded.next_retry_at ELSE NULL END,
                body_sha256 = COALESCE(excluded.body_sha256, hlist_manifest.body_sha256),
                last_attempt_at = excluded.last_attempt_at,
                captured_at = COALESCE(excluded.captured_at, hlist_manifest.captured_at)
            """,
            (
                kw,
                json.dumps([kw]),
                kw,
                status,
                inc,
                last_error,
                next_retry_at,
                body_sha256,
                now,
                now,
                captured_at,
                inc,
            ),
        )
        self.conn.commit()

    def get_hlist_manifest_entry(self, primary_keyword: str) -> Optional[dict[str, Any]]:
        row = self.conn.execute(
            "SELECT * FROM hlist_manifest WHERE primary_keyword = ?",
            (primary_keyword.strip().upper(),),
        ).fetchone()
        return dict(row) if row else None

    def get_hlist_manifest_queue(
        self, *, now_ts: Optional[float] = None, limit: int = 50, include_retries: bool = True
    ) -> list[dict[str, Any]]:
        ts = float(now_ts if now_ts is not None else (self._wall_clock() if self._wall_clock else time.time()))
        if include_retries:
            rows = self.conn.execute(
                """
                SELECT * FROM hlist_manifest
                WHERE status = 'pending'
                   OR (status = 'retry_scheduled' AND attempts < max_attempts AND (next_retry_at IS NULL OR next_retry_at <= ?))
                ORDER BY CASE WHEN status = 'pending' THEN 0 ELSE 1 END, min_level ASC, attempts ASC, primary_keyword ASC
                LIMIT ?
                """,
                (ts, max(1, int(limit))),
            ).fetchall()
        else:
            rows = self.conn.execute(
                """
                SELECT * FROM hlist_manifest
                WHERE status = 'pending'
                ORDER BY min_level ASC, primary_keyword ASC
                LIMIT ?
                """,
                (max(1, int(limit)),),
            ).fetchall()
        return [dict(r) for r in rows]

    def get_hlist_completeness_report(self, *, include_missing_limit: int = 200) -> dict[str, Any]:
        counts = {
            str(r["status"]): int(r["c"])
            for r in self.conn.execute(
                "SELECT status, COUNT(*) AS c FROM hlist_manifest GROUP BY status"
            ).fetchall()
        }
        manifest_total = sum(counts.values())
        max_run_row = self.conn.execute(
            "SELECT COALESCE(MAX(expected_total), 0) AS m FROM hlist_crawl_runs"
        ).fetchone()
        expected_total = max(manifest_total, int(max_run_row["m"] if max_run_row else 0))
        acquired = counts.get("captured", 0)
        refused = counts.get("refused", 0)
        imm = counts.get("immortal_only", 0)
        pending = counts.get("pending", 0)
        retry_sched = counts.get("retry_scheduled", 0)
        failed = counts.get("failed", 0)
        accounted = acquired + refused + imm
        unaccounted = max(0, expected_total - manifest_total)
        help_bodies = int(
            self.conn.execute(
                "SELECT COUNT(*) AS c FROM help_topics WHERE body_plain IS NOT NULL"
            ).fetchone()["c"]
        )
        archive_unique = int(
            self.conn.execute(
                "SELECT COUNT(DISTINCT primary_keyword) AS c FROM help_entry_archive"
            ).fetchone()["c"]
        )
        missing_rows = self.conn.execute(
            """
            SELECT primary_keyword, status, attempts, last_error
            FROM hlist_manifest
            WHERE status IN ('pending', 'retry_scheduled', 'failed')
            ORDER BY min_level ASC, primary_keyword ASC
            LIMIT ?
            """,
            (max(1, int(include_missing_limit)),),
        ).fetchall()
        latest_run = self.conn.execute(
            "SELECT * FROM hlist_crawl_runs ORDER BY started_at DESC LIMIT 1"
        ).fetchone()
        pct = round((accounted / expected_total) * 100.0, 2) if expected_total > 0 else 0.0
        is_complete = bool(
            expected_total > 0
            and pending == 0
            and retry_sched == 0
            and failed == 0
            and unaccounted == 0
            and accounted >= expected_total
        )
        return {
            "expected_total": expected_total,
            "manifest_total": manifest_total,
            "acquired_count": acquired,
            "refused_count": refused,
            "immortal_only_count": imm,
            "pending_count": pending,
            "retry_scheduled_count": retry_sched,
            "failed_count": failed,
            "unaccounted_gap": unaccounted,
            "help_topics_with_body": help_bodies,
            "archived_unique_topics": archive_unique,
            "completeness_pct": pct,
            "is_complete": is_complete,
            "missing_keywords": [dict(r) for r in missing_rows],
            "latest_run": dict(latest_run) if latest_run else None,
        }

    def archive_help_entry_verbatim(
        self,
        primary_keyword: str,
        body_raw_ansi: str,
        body_plain: str,
        *,
        captured_by_char: Optional[str] = None,
        source_command: str = "",
    ) -> str:
        kw = primary_keyword.strip().upper()
        raw_s = "" if body_raw_ansi is None else str(body_raw_ansi)
        plain_s = "" if body_plain is None else str(body_plain)
        sha = hashlib.sha256(plain_s.encode("utf-8", errors="replace")).hexdigest()
        self.conn.execute(
            """
            INSERT OR IGNORE INTO help_entry_archive (
                primary_keyword, body_sha256, body_raw_ansi, body_plain,
                byte_length, line_count, captured_by_char, source_command, captured_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                kw,
                sha,
                raw_s,
                plain_s,
                len(raw_s.encode("utf-8", errors="replace")),
                len(plain_s.splitlines()),
                captured_by_char,
                source_command,
                utc_now_iso(),
            ),
        )
        self.conn.commit()
        return sha

    def get_help_archive_entries(
        self, primary_keyword: Optional[str] = None, *, limit: int = 5000
    ) -> list[dict[str, Any]]:
        if primary_keyword is not None:
            rows = self.conn.execute(
                """
                SELECT * FROM help_entry_archive
                WHERE primary_keyword = ?
                ORDER BY captured_at ASC, id ASC
                LIMIT ?
                """,
                (primary_keyword.strip().upper(), max(1, int(limit))),
            ).fetchall()
        else:
            rows = self.conn.execute(
                "SELECT * FROM help_entry_archive ORDER BY primary_keyword ASC, id ASC LIMIT ?",
                (max(1, int(limit)),),
            ).fetchall()
        return [dict(r) for r in rows]

    def verify_help_archive_integrity(self) -> dict[str, Any]:
        rows = self.conn.execute(
            "SELECT id, primary_keyword, body_sha256, body_plain FROM help_entry_archive"
        ).fetchall()
        mismatches: list[dict[str, Any]] = []
        for r in rows:
            actual = hashlib.sha256(str(r["body_plain"]).encode("utf-8", errors="replace")).hexdigest()
            if actual != str(r["body_sha256"]):
                mismatches.append(
                    {"id": int(r["id"]), "primary_keyword": str(r["primary_keyword"]), "expected": str(r["body_sha256"]), "actual": actual}
                )
        return {
            "checked": len(rows),
            "corrupted_count": len(mismatches),
            "integrity_ok": len(mismatches) == 0,
            "mismatches": mismatches[:25],
        }

    def upsert_world_knowledge_entry(
        self,
        entry_key: str,
        category: str,
        name: str,
        *,
        source_topic: str = "",
        source_sha256: str = "",
        summary: str = "",
        structured: Optional[dict[str, Any]] = None,
        provenance: str = "documented",
        confidence: float = 0.75,
    ) -> dict[str, Any]:
        if provenance not in WORLD_INTEL_PROVENANCE_RANK:
            raise ValueError(f"Invalid world intelligence provenance: {provenance}")
        if category not in WORLD_INTEL_CATEGORIES:
            raise ValueError(f"Invalid world intelligence category: {category}")
        now = utc_now_iso()
        s_json = json.dumps(structured or {}, sort_keys=True)
        self.conn.execute(
            """
            INSERT INTO world_knowledge_entries (
                entry_key, category, name, source_topic, source_sha256,
                summary, structured_json, provenance, confidence, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(entry_key, provenance) DO UPDATE SET
                category = excluded.category,
                name = excluded.name,
                source_topic = CASE WHEN excluded.source_topic != '' THEN excluded.source_topic ELSE world_knowledge_entries.source_topic END,
                source_sha256 = CASE WHEN excluded.source_sha256 != '' THEN excluded.source_sha256 ELSE world_knowledge_entries.source_sha256 END,
                summary = CASE WHEN excluded.summary != '' THEN excluded.summary ELSE world_knowledge_entries.summary END,
                structured_json = excluded.structured_json,
                confidence = MAX(world_knowledge_entries.confidence, excluded.confidence),
                updated_at = excluded.updated_at
            """,
            (entry_key, category, name, source_topic, source_sha256, summary, s_json, provenance, float(confidence), now),
        )
        self.conn.commit()
        return {"entry_key": entry_key, "category": category, "name": name, "provenance": provenance}

    def get_world_knowledge_entries(
        self,
        *,
        entry_key: Optional[str] = None,
        category: Optional[str] = None,
        name_query: Optional[str] = None,
        provenance: Optional[str] = None,
        min_confidence: float = 0.0,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        clauses = ["confidence >= ?"]
        params: list[Any] = [float(min_confidence)]
        if entry_key is not None:
            clauses.append("entry_key = ?")
            params.append(entry_key)
        if category is not None:
            clauses.append("category = ?")
            params.append(category)
        if name_query is not None:
            clauses.append("(LOWER(name) LIKE ? OR LOWER(summary) LIKE ? OR LOWER(source_topic) LIKE ?)")
            like = f"%{name_query.strip().lower()}%"
            params.extend([like, like, like])
        if provenance is not None:
            clauses.append("provenance = ?")
            params.append(provenance)
        params.append(max(1, int(limit)))
        rows = self.conn.execute(
            f"SELECT * FROM world_knowledge_entries WHERE {' AND '.join(clauses)} ORDER BY updated_at DESC LIMIT ?",
            tuple(params),
        ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            try:
                d["structured"] = json.loads(d.get("structured_json") or "{}")
            except Exception:
                d["structured"] = {}
            out.append(d)
        return out

    def upsert_ascii_map(
        self,
        map_id: str,
        source_topic: str,
        source_sha256: str,
        raw_map_ansi: str,
        raw_map_plain: str,
        *,
        area_name: Optional[str] = None,
        title: str = "",
        nodes: Optional[list[dict[str, Any]]] = None,
        edges: Optional[list[dict[str, Any]]] = None,
        associated_room_vnums: Optional[list[int]] = None,
        provenance: str = "documented",
        confidence: float = 0.75,
    ) -> None:
        now = utc_now_iso()
        self.conn.execute(
            """
            INSERT INTO ascii_maps (
                map_id, source_topic, source_sha256, area_name, title,
                raw_map_ansi, raw_map_plain, nodes_json, edges_json,
                associated_room_vnums_json, provenance, confidence, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(map_id) DO UPDATE SET
                area_name = COALESCE(excluded.area_name, ascii_maps.area_name),
                title = CASE WHEN excluded.title != '' THEN excluded.title ELSE ascii_maps.title END,
                nodes_json = excluded.nodes_json,
                edges_json = excluded.edges_json,
                associated_room_vnums_json = excluded.associated_room_vnums_json,
                updated_at = excluded.updated_at
            """,
            (
                map_id,
                source_topic,
                source_sha256,
                area_name,
                title,
                raw_map_ansi,
                raw_map_plain,
                json.dumps(nodes or []),
                json.dumps(edges or []),
                json.dumps(sorted(set(int(v) for v in (associated_room_vnums or [])))),
                provenance,
                float(confidence),
                now,
                now,
            ),
        )
        self.conn.commit()

    def get_ascii_maps(
        self, *, source_topic: Optional[str] = None, area_name: Optional[str] = None, limit: int = 200
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if source_topic is not None:
            clauses.append("UPPER(source_topic) = UPPER(?)")
            params.append(source_topic)
        if area_name is not None:
            clauses.append("LOWER(COALESCE(area_name, '')) = LOWER(?)")
            params.append(area_name)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(max(1, int(limit)))
        rows = self.conn.execute(
            f"SELECT * FROM ascii_maps {where} ORDER BY map_id ASC LIMIT ?",
            tuple(params),
        ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            for src_k, dst_k in (
                ("nodes_json", "nodes"),
                ("edges_json", "edges"),
                ("associated_room_vnums_json", "associated_room_vnums"),
            ):
                try:
                    d[dst_k] = json.loads(d.get(src_k) or "[]")
                except Exception:
                    d[dst_k] = []
            out.append(d)
        return out

    def upsert_ascii_map_connection(
        self,
        map_id: str,
        from_label: str,
        to_label: str,
        direction: str,
        *,
        connector_symbol: str = "",
        from_area: Optional[str] = None,
        to_area: Optional[str] = None,
        from_room_vnum: Optional[int] = None,
        to_room_vnum: Optional[int] = None,
        connection_status: str = "inferred_map_connection",
        provenance: str = "map_inferred",
        confidence: float = 0.45,
    ) -> None:
        if connection_status not in {"inferred_map_connection", "confirmed_live_exit"}:
            raise ValueError(f"Invalid ascii_map_connection status: {connection_status}")
        self.conn.execute(
            """
            INSERT INTO ascii_map_connections (
                map_id, from_label, to_label, direction, connector_symbol,
                from_area, to_area, from_room_vnum, to_room_vnum,
                connection_status, provenance, confidence
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(map_id, from_label, to_label, direction) DO UPDATE SET
                from_area = COALESCE(excluded.from_area, ascii_map_connections.from_area),
                to_area = COALESCE(excluded.to_area, ascii_map_connections.to_area),
                from_room_vnum = COALESCE(excluded.from_room_vnum, ascii_map_connections.from_room_vnum),
                to_room_vnum = COALESCE(excluded.to_room_vnum, ascii_map_connections.to_room_vnum),
                connection_status = CASE
                    WHEN ascii_map_connections.connection_status = 'confirmed_live_exit'
                    THEN 'confirmed_live_exit' ELSE excluded.connection_status END,
                provenance = CASE
                    WHEN ascii_map_connections.connection_status = 'confirmed_live_exit'
                    THEN 'verified_mechanic' ELSE excluded.provenance END,
                confidence = MAX(ascii_map_connections.confidence, excluded.confidence)
            """,
            (
                map_id,
                from_label,
                to_label,
                direction.lower(),
                connector_symbol,
                from_area,
                to_area,
                from_room_vnum,
                to_room_vnum,
                connection_status,
                provenance,
                float(confidence),
            ),
        )
        self.conn.commit()

    def get_ascii_map_connections(
        self,
        *,
        map_id: Optional[str] = None,
        area_name: Optional[str] = None,
        connection_status: Optional[str] = None,
        limit: int = 500,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if map_id is not None:
            clauses.append("map_id = ?")
            params.append(map_id)
        if area_name is not None:
            clauses.append("(LOWER(COALESCE(from_area, '')) = LOWER(?) OR LOWER(COALESCE(to_area, '')) = LOWER(?))")
            params.extend([area_name, area_name])
        if connection_status is not None:
            clauses.append("connection_status = ?")
            params.append(connection_status)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(max(1, int(limit)))
        rows = self.conn.execute(
            f"SELECT * FROM ascii_map_connections {where} ORDER BY id ASC LIMIT ?",
            tuple(params),
        ).fetchall()
        return [dict(r) for r in rows]

    def upsert_world_relationship(
        self,
        src_type: str,
        src_name: str,
        relation: str,
        dst_type: str,
        dst_name: str,
        *,
        conditions: Optional[dict[str, Any]] = None,
        source_topic: str = "",
        provenance: str = "documented",
        confidence: float = 0.75,
    ) -> None:
        if provenance not in WORLD_INTEL_PROVENANCE_RANK:
            raise ValueError(f"Invalid relationship provenance: {provenance}")
        now = utc_now_iso()
        self.conn.execute(
            """
            INSERT INTO world_relationships (
                src_type, src_name, relation, dst_type, dst_name,
                conditions_json, source_topic, provenance, confidence, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(src_type, src_name, relation, dst_type, dst_name, provenance) DO UPDATE SET
                conditions_json = excluded.conditions_json,
                source_topic = CASE WHEN excluded.source_topic != '' THEN excluded.source_topic ELSE world_relationships.source_topic END,
                confidence = MAX(world_relationships.confidence, excluded.confidence),
                updated_at = excluded.updated_at
            """,
            (
                src_type.strip().lower(),
                src_name.strip(),
                relation.strip().lower(),
                dst_type.strip().lower(),
                dst_name.strip(),
                json.dumps(conditions or {}, sort_keys=True),
                source_topic,
                provenance,
                float(confidence),
                now,
                now,
            ),
        )
        self.conn.commit()

    def query_world_relationships(
        self,
        entity_name: Optional[str] = None,
        *,
        entity_type: Optional[str] = None,
        relation: Optional[str] = None,
        direction: str = "both",
        provenance: Optional[str] = None,
        min_confidence: float = 0.0,
        verified_only: bool = False,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        clauses = ["confidence >= ?"]
        params: list[Any] = [float(min_confidence)]
        if entity_name is not None:
            en = entity_name.strip().lower()
            if direction == "out":
                clauses.append("LOWER(src_name) = ?")
                params.append(en)
                if entity_type:
                    clauses.append("src_type = ?")
                    params.append(entity_type.strip().lower())
            elif direction == "in":
                clauses.append("LOWER(dst_name) = ?")
                params.append(en)
                if entity_type:
                    clauses.append("dst_type = ?")
                    params.append(entity_type.strip().lower())
            else:
                if entity_type:
                    et = entity_type.strip().lower()
                    clauses.append("((LOWER(src_name) = ? AND src_type = ?) OR (LOWER(dst_name) = ? AND dst_type = ?))")
                    params.extend([en, et, en, et])
                else:
                    clauses.append("(LOWER(src_name) = ? OR LOWER(dst_name) = ?)")
                    params.extend([en, en])
        elif entity_type:
            et = entity_type.strip().lower()
            clauses.append("(src_type = ? OR dst_type = ?)")
            params.extend([et, et])
        if relation is not None:
            clauses.append("relation = ?")
            params.append(relation.strip().lower())
        if provenance is not None:
            clauses.append("provenance = ?")
            params.append(provenance)
        if verified_only:
            clauses.append("provenance IN ('live_observation', 'verified_mechanic')")
        params.append(max(1, int(limit)))
        rows = self.conn.execute(
            f"SELECT * FROM world_relationships WHERE {' AND '.join(clauses)} ORDER BY confidence DESC, id ASC LIMIT ?",
            tuple(params),
        ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            try:
                d["conditions"] = json.loads(d.get("conditions_json") or "{}")
            except Exception:
                d["conditions"] = {}
            out.append(d)
        return out

    def upsert_command_capability(
        self,
        command_name: str,
        *,
        syntax: Optional[list[str]] = None,
        arguments: Optional[list[str]] = None,
        requirements: Optional[list[str]] = None,
        restrictions: Optional[list[str]] = None,
        aliases: Optional[list[str]] = None,
        known_responses: Optional[list[str]] = None,
        help_keyword: Optional[str] = None,
        help_sha256: Optional[str] = None,
        provenance: str = "documented",
        confidence: float = 0.75,
        verified_live: bool = False,
    ) -> None:
        cmd = command_name.strip().lower()
        if not cmd:
            return
        now = utc_now_iso()
        self.conn.execute(
            """
            INSERT INTO command_capabilities (
                command_name, syntax_json, arguments_json, requirements_json,
                restrictions_json, aliases_json, known_responses_json,
                help_keyword, help_sha256, provenance, confidence, verified_live, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(command_name) DO UPDATE SET
                syntax_json = CASE WHEN excluded.syntax_json != '[]' THEN excluded.syntax_json ELSE command_capabilities.syntax_json END,
                arguments_json = CASE WHEN excluded.arguments_json != '[]' THEN excluded.arguments_json ELSE command_capabilities.arguments_json END,
                requirements_json = CASE WHEN excluded.requirements_json != '[]' THEN excluded.requirements_json ELSE command_capabilities.requirements_json END,
                restrictions_json = CASE WHEN excluded.restrictions_json != '[]' THEN excluded.restrictions_json ELSE command_capabilities.restrictions_json END,
                aliases_json = CASE WHEN excluded.aliases_json != '[]' THEN excluded.aliases_json ELSE command_capabilities.aliases_json END,
                known_responses_json = CASE WHEN excluded.known_responses_json != '[]' THEN excluded.known_responses_json ELSE command_capabilities.known_responses_json END,
                help_keyword = COALESCE(excluded.help_keyword, command_capabilities.help_keyword),
                help_sha256 = COALESCE(excluded.help_sha256, command_capabilities.help_sha256),
                provenance = CASE WHEN excluded.verified_live = 1 THEN excluded.provenance ELSE command_capabilities.provenance END,
                confidence = MAX(command_capabilities.confidence, excluded.confidence),
                verified_live = MAX(command_capabilities.verified_live, excluded.verified_live),
                updated_at = excluded.updated_at
            """,
            (
                cmd,
                json.dumps(list(syntax or [])),
                json.dumps(list(arguments or [])),
                json.dumps(list(requirements or [])),
                json.dumps(list(restrictions or [])),
                json.dumps(list(aliases or [])),
                json.dumps(list(known_responses or [])),
                help_keyword,
                help_sha256,
                provenance,
                float(confidence),
                1 if verified_live else 0,
                now,
            ),
        )
        self.conn.commit()

    def get_command_capability(self, command_name: str) -> Optional[dict[str, Any]]:
        row = self.conn.execute(
            "SELECT * FROM command_capabilities WHERE command_name = ?",
            (command_name.strip().lower(),),
        ).fetchone()
        if not row:
            return None
        d = dict(row)
        for col in ("syntax", "arguments", "requirements", "restrictions", "aliases", "known_responses"):
            try:
                d[col] = json.loads(d.get(f"{col}_json") or "[]")
            except Exception:
                d[col] = []
        d["verified_live"] = bool(d.get("verified_live"))
        return d

    def list_command_capabilities(self, *, verified_only: bool = False, limit: int = 500) -> list[dict[str, Any]]:
        where = "WHERE verified_live = 1" if verified_only else ""
        rows = self.conn.execute(
            f"SELECT command_name FROM command_capabilities {where} ORDER BY command_name ASC LIMIT ?",
            (max(1, int(limit)),),
        ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            item = self.get_command_capability(str(r["command_name"]))
            if item is not None:
                out.append(item)
        return out

    def record_knowledge_contradiction(
        self,
        entity_type: str,
        entity_name: str,
        field_name: str,
        claim_a_value: str,
        claim_a_provenance: str,
        claim_a_source: str,
        claim_a_confidence: float,
        claim_b_value: str,
        claim_b_provenance: str,
        claim_b_source: str,
        claim_b_confidence: float,
        *,
        status: str = "open",
        resolution_note: str = "",
    ) -> int:
        now = utc_now_iso()
        cur = self.conn.execute(
            """
            INSERT INTO knowledge_contradictions (
                entity_type, entity_name, field_name,
                claim_a_value, claim_a_provenance, claim_a_source, claim_a_confidence,
                claim_b_value, claim_b_provenance, claim_b_source, claim_b_confidence,
                status, resolution_note, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(entity_type, entity_name, field_name, claim_a_value, claim_b_value) DO UPDATE SET
                resolution_note = CASE WHEN excluded.resolution_note != '' THEN excluded.resolution_note ELSE knowledge_contradictions.resolution_note END,
                updated_at = excluded.updated_at
            """,
            (
                entity_type,
                entity_name,
                field_name,
                claim_a_value,
                claim_a_provenance,
                claim_a_source,
                float(claim_a_confidence),
                claim_b_value,
                claim_b_provenance,
                claim_b_source,
                float(claim_b_confidence),
                status,
                resolution_note,
                now,
                now,
            ),
        )
        self.conn.commit()
        return int(cur.lastrowid or 0)

    def get_knowledge_contradictions(
        self,
        *,
        entity_type: Optional[str] = None,
        entity_name: Optional[str] = None,
        status: Optional[str] = None,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if entity_type is not None:
            clauses.append("entity_type = ?")
            params.append(entity_type)
        if entity_name is not None:
            clauses.append("LOWER(entity_name) = LOWER(?)")
            params.append(entity_name)
        if status is not None:
            clauses.append("status = ?")
            params.append(status)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(max(1, int(limit)))
        rows = self.conn.execute(
            f"SELECT * FROM knowledge_contradictions {where} ORDER BY id DESC LIMIT ?",
            tuple(params),
        ).fetchall()
        return [dict(r) for r in rows]

    def get_world_intelligence_summary(self) -> dict[str, Any]:
        entries_by_cat = {
            str(r["category"]): int(r["c"])
            for r in self.conn.execute(
                "SELECT category, COUNT(*) AS c FROM world_knowledge_entries GROUP BY category"
            ).fetchall()
        }
        entries_by_prov = {
            str(r["provenance"]): int(r["c"])
            for r in self.conn.execute(
                "SELECT provenance, COUNT(*) AS c FROM world_knowledge_entries GROUP BY provenance"
            ).fetchall()
        }
        map_count = int(self.conn.execute("SELECT COUNT(*) AS c FROM ascii_maps").fetchone()["c"])
        map_conn_by_status = {
            str(r["connection_status"]): int(r["c"])
            for r in self.conn.execute(
                "SELECT connection_status, COUNT(*) AS c FROM ascii_map_connections GROUP BY connection_status"
            ).fetchall()
        }
        rel_count = int(self.conn.execute("SELECT COUNT(*) AS c FROM world_relationships").fetchone()["c"])
        cmd_cap_count = int(self.conn.execute("SELECT COUNT(*) AS c FROM command_capabilities").fetchone()["c"])
        cmd_cap_live = int(self.conn.execute("SELECT COUNT(*) AS c FROM command_capabilities WHERE verified_live = 1").fetchone()["c"])
        open_contradictions = int(
            self.conn.execute("SELECT COUNT(*) AS c FROM knowledge_contradictions WHERE status = 'open'").fetchone()["c"]
        )
        archive_rows = int(self.conn.execute("SELECT COUNT(*) AS c FROM help_entry_archive").fetchone()["c"])
        return {
            "archive_versions_total": archive_rows,
            "entries_total": sum(entries_by_cat.values()),
            "entries_by_category": entries_by_cat,
            "entries_by_provenance": entries_by_prov,
            "ascii_maps_total": map_count,
            "ascii_map_connections_by_status": map_conn_by_status,
            "relationships_total": rel_count,
            "command_capabilities_total": cmd_cap_count,
            "command_capabilities_verified_live": cmd_cap_live,
            "open_contradictions": open_contradictions,
        }

    # ------------------------------------------------------------------
    # Development-only direct Telnet research & phase transition records
    # ------------------------------------------------------------------
    def start_research_session(
        self,
        session_id: str,
        *,
        host: str,
        port: int,
        char_name: Optional[str] = None,
        phase: str = "dev_research",
        status: str = "connecting",
        capture_id: Optional[str] = None,
        last_error: Optional[str] = None,
    ) -> str:
        if phase not in VALID_RUNTIME_PHASES:
            raise ValueError(f"Invalid runtime phase: {phase}")
        if status not in _VALID_RESEARCH_SESSION_STATUSES:
            raise ValueError(f"Invalid research session status: {status}")
        now = utc_now_iso()
        self.conn.execute(
            """
            INSERT INTO research_sessions (
                session_id, host, port, char_name, phase, status, capture_id, last_error, started_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(session_id) DO UPDATE SET
                status = excluded.status,
                capture_id = COALESCE(excluded.capture_id, research_sessions.capture_id),
                last_error = excluded.last_error
            """,
            (session_id, str(host), int(port), char_name, phase, status, capture_id, last_error, now),
        )
        self.conn.commit()
        return session_id

    def update_research_session(
        self,
        session_id: str,
        *,
        status: Optional[str] = None,
        char_name: Optional[str] = None,
        disconnect_count: Optional[int] = None,
        reconnect_count: Optional[int] = None,
        commands_sent: Optional[int] = None,
        lines_received: Optional[int] = None,
        bytes_received: Optional[int] = None,
        hlist_acquired_count: Optional[int] = None,
        hlist_expected_total: Optional[int] = None,
        capture_id: Optional[str] = None,
        last_error: Optional[str] = None,
        mark_authenticated: bool = False,
        mark_ended: bool = False,
    ) -> None:
        if status is not None and status not in _VALID_RESEARCH_SESSION_STATUSES:
            raise ValueError(f"Invalid research session status: {status}")
        auth_ts = utc_now_iso() if mark_authenticated else None
        end_ts = utc_now_iso() if mark_ended else None
        self.conn.execute(
            """
            UPDATE research_sessions
            SET status = COALESCE(?, status),
                char_name = COALESCE(?, char_name),
                disconnect_count = COALESCE(?, disconnect_count),
                reconnect_count = COALESCE(?, reconnect_count),
                commands_sent = COALESCE(?, commands_sent),
                lines_received = COALESCE(?, lines_received),
                bytes_received = COALESCE(?, bytes_received),
                hlist_acquired_count = COALESCE(?, hlist_acquired_count),
                hlist_expected_total = COALESCE(?, hlist_expected_total),
                capture_id = COALESCE(?, capture_id),
                last_error = CASE WHEN ? IS NOT NULL THEN ? ELSE last_error END,
                authenticated_at = COALESCE(?, authenticated_at),
                ended_at = COALESCE(?, ended_at)
            WHERE session_id = ?
            """,
            (
                status,
                char_name,
                disconnect_count,
                reconnect_count,
                commands_sent,
                lines_received,
                bytes_received,
                hlist_acquired_count,
                hlist_expected_total,
                capture_id,
                last_error,
                last_error,
                auth_ts,
                end_ts,
                session_id,
            ),
        )
        self.conn.commit()

    def get_research_session(self, session_id: str) -> Optional[dict[str, Any]]:
        row = self.conn.execute(
            "SELECT * FROM research_sessions WHERE session_id = ?",
            (session_id,),
        ).fetchone()
        return dict(row) if row else None

    def list_research_sessions(self, *, limit: int = 50) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM research_sessions ORDER BY started_at DESC LIMIT ?",
            (max(1, int(limit)),),
        ).fetchall()
        return [dict(r) for r in rows]

    def record_research_experiment(
        self,
        experiment_id: str,
        *,
        session_id: Optional[str],
        title: str,
        hypothesis: str = "",
        protocol: Optional[dict[str, Any]] = None,
        variables: Optional[dict[str, Any]] = None,
        commands: Optional[list[str]] = None,
        raw_observations: Optional[list[dict[str, Any]]] = None,
        result_summary: str = "",
        status: str = "completed",
        provenance: str = "live_observation",
        confidence: float = 0.85,
        uncertainty_notes: str = "",
        validated_discoveries: Optional[list[dict[str, Any]]] = None,
        completed: bool = True,
    ) -> str:
        if provenance not in VALID_RESEARCH_EVIDENCE_PROVENANCES:
            raise ValueError(
                f"Invalid research experiment provenance {provenance!r}; synthetic/simulated evidence is forbidden."
            )
        if status not in _VALID_RESEARCH_EXPERIMENT_STATUSES:
            raise ValueError(f"Invalid research experiment status: {status}")
        now = utc_now_iso()
        done_ts = now if completed else None
        self.conn.execute(
            """
            INSERT INTO research_experiments (
                experiment_id, session_id, title, hypothesis, protocol_json, variables_json,
                commands_json, raw_observations_json, result_summary, status, provenance,
                confidence, uncertainty_notes, validated_discoveries_json, created_at, completed_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(experiment_id) DO UPDATE SET
                raw_observations_json = excluded.raw_observations_json,
                result_summary = excluded.result_summary,
                status = excluded.status,
                provenance = excluded.provenance,
                confidence = excluded.confidence,
                uncertainty_notes = excluded.uncertainty_notes,
                validated_discoveries_json = excluded.validated_discoveries_json,
                completed_at = COALESCE(excluded.completed_at, research_experiments.completed_at)
            """,
            (
                experiment_id,
                session_id,
                str(title),
                str(hypothesis),
                json.dumps(protocol or {}, sort_keys=True),
                json.dumps(variables or {}, sort_keys=True),
                json.dumps(list(commands or [])),
                json.dumps(list(raw_observations or [])),
                str(result_summary),
                status,
                provenance,
                float(confidence),
                str(uncertainty_notes),
                json.dumps(list(validated_discoveries or [])),
                now,
                done_ts,
            ),
        )
        self.conn.commit()
        return experiment_id

    def get_research_experiment(self, experiment_id: str) -> Optional[dict[str, Any]]:
        row = self.conn.execute(
            "SELECT * FROM research_experiments WHERE experiment_id = ?",
            (experiment_id,),
        ).fetchone()
        if not row:
            return None
        d = dict(row)
        for src_k, dst_k, default in (
            ("protocol_json", "protocol", {}),
            ("variables_json", "variables", {}),
            ("commands_json", "commands", []),
            ("raw_observations_json", "raw_observations", []),
            ("validated_discoveries_json", "validated_discoveries", []),
        ):
            try:
                d[dst_k] = json.loads(d.get(src_k) or json.dumps(default))
            except Exception:
                d[dst_k] = default
        return d

    def list_research_experiments(
        self, *, session_id: Optional[str] = None, limit: int = 100
    ) -> list[dict[str, Any]]:
        if session_id is not None:
            rows = self.conn.execute(
                "SELECT experiment_id FROM research_experiments WHERE session_id = ? ORDER BY created_at DESC LIMIT ?",
                (session_id, max(1, int(limit))),
            ).fetchall()
        else:
            rows = self.conn.execute(
                "SELECT experiment_id FROM research_experiments ORDER BY created_at DESC LIMIT ?",
                (max(1, int(limit)),),
            ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            item = self.get_research_experiment(str(r["experiment_id"]))
            if item is not None:
                out.append(item)
        return out

    def record_transport_phase_transition(
        self,
        *,
        from_phase: str,
        to_phase: str,
        reason: str,
        telnet_disconnected: bool,
        mudlet_exclusive: bool,
    ) -> dict[str, Any]:
        if from_phase not in VALID_RUNTIME_PHASES or to_phase not in VALID_RUNTIME_PHASES:
            raise ValueError(f"Invalid transport phase transition: {from_phase} -> {to_phase}")
        retained_help = int(self.conn.execute("SELECT COUNT(*) AS c FROM help_topics WHERE body_plain IS NOT NULL").fetchone()["c"])
        retained_arch = int(self.conn.execute("SELECT COUNT(*) AS c FROM help_entry_archive").fetchone()["c"])
        retained_rooms = int(self.conn.execute("SELECT COUNT(*) AS c FROM rooms").fetchone()["c"])
        retained_rels = int(self.conn.execute("SELECT COUNT(*) AS c FROM world_relationships").fetchone()["c"])
        retained_exps = int(self.conn.execute("SELECT COUNT(*) AS c FROM research_experiments").fetchone()["c"])
        now = utc_now_iso()
        cur = self.conn.execute(
            """
            INSERT INTO transport_phase_transitions (
                from_phase, to_phase, reason, telnet_disconnected, mudlet_exclusive,
                retained_help_topics, retained_archive_rows, retained_rooms,
                retained_relationships, retained_experiments, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                from_phase,
                to_phase,
                str(reason),
                1 if telnet_disconnected else 0,
                1 if mudlet_exclusive else 0,
                retained_help,
                retained_arch,
                retained_rooms,
                retained_rels,
                retained_exps,
                now,
            ),
        )
        self.conn.commit()
        return {
            "id": int(cur.lastrowid or 0),
            "from_phase": from_phase,
            "to_phase": to_phase,
            "reason": str(reason),
            "telnet_disconnected": bool(telnet_disconnected),
            "mudlet_exclusive": bool(mudlet_exclusive),
            "retained": {
                "help_topics_with_body": retained_help,
                "help_archive_rows": retained_arch,
                "rooms": retained_rooms,
                "world_relationships": retained_rels,
                "research_experiments": retained_exps,
            },
            "created_at": now,
        }

    def get_transport_phase_transitions(self, *, limit: int = 50) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM transport_phase_transitions ORDER BY id DESC LIMIT ?",
            (max(1, int(limit)),),
        ).fetchall()
        return [dict(r) for r in rows]

    # ── Autonomous Development Research Progression (character-isolated) ──────

    @staticmethod
    def _normalize_char_key(char_name: str) -> str:
        key = str(char_name or "").strip().lower()
        if not key:
            raise ValueError("Character name must be non-empty for research progression storage")
        return key

    @staticmethod
    def _decode_json_field(raw: Any, default: Any) -> Any:
        if raw is None or raw == "":
            return default
        if isinstance(raw, type(default)):
            return raw
        try:
            return json.loads(str(raw))
        except Exception:
            return default

    def upsert_research_character(
        self,
        char_name: str,
        *,
        class_name: Optional[str] = None,
        race: Optional[str] = None,
        deity: Optional[str] = None,
        level: Optional[int] = None,
        target_level: Optional[int] = None,
        xp_cur: Optional[int] = None,
        xp_needed: Optional[int] = None,
        total_xp_gained: Optional[int] = None,
        total_kills: Optional[int] = None,
        total_deaths: Optional[int] = None,
        total_quests_completed: Optional[int] = None,
        rooms_discovered: Optional[int] = None,
        gear_score: Optional[float] = None,
        current_area: Optional[str] = None,
        current_room_key: Optional[str] = None,
        current_room_vnum: Optional[int] = None,
        current_objective: Optional[str] = None,
        hp_cur: Optional[int] = None,
        hp_max: Optional[int] = None,
        resource_cur: Optional[int] = None,
        resource_max: Optional[int] = None,
        resource_type: Optional[str] = None,
        mv_cur: Optional[int] = None,
        mv_max: Optional[int] = None,
        train_points: Optional[int] = None,
        practice_points: Optional[int] = None,
        total_copper: Optional[int] = None,
        stats: Optional[dict[str, Any]] = None,
        skills: Optional[dict[str, Any]] = None,
        equipment: Optional[list[Any]] = None,
        inventory: Optional[list[Any]] = None,
        active_quests: Optional[list[Any]] = None,
        affects: Optional[list[Any]] = None,
        explored_rooms: Optional[list[str]] = None,
        capabilities: Optional[dict[str, Any]] = None,
        lessons: Optional[list[str]] = None,
        status: Optional[str] = None,
        cycles_completed: Optional[int] = None,
        total_commands_sent: Optional[int] = None,
        last_session_id: Optional[str] = None,
    ) -> dict[str, Any]:
        char_key = self._normalize_char_key(char_name)
        if status is not None and status not in _VALID_RESEARCH_CHAR_STATUSES:
            raise ValueError(f"Invalid research character status: {status!r}")
        existing = self.get_research_character(char_key)
        now = utc_now_iso()
        merged = {
            "char_key": char_key,
            "char_name": str(char_name).strip(),
            "class_name": str(class_name if class_name is not None else (existing or {}).get("class_name", "")),
            "race": str(race if race is not None else (existing or {}).get("race", "")),
            "deity": str(deity if deity is not None else (existing or {}).get("deity", "")),
            "level": int(level if level is not None else (existing or {}).get("level", 1)),
            "target_level": int(target_level if target_level is not None else (existing or {}).get("target_level", 100)),
            "xp_cur": int(xp_cur if xp_cur is not None else (existing or {}).get("xp_cur", 0)),
            "xp_needed": int(xp_needed if xp_needed is not None else (existing or {}).get("xp_needed", 0)),
            "total_xp_gained": int(total_xp_gained if total_xp_gained is not None else (existing or {}).get("total_xp_gained", 0)),
            "total_kills": int(total_kills if total_kills is not None else (existing or {}).get("total_kills", 0)),
            "total_deaths": int(total_deaths if total_deaths is not None else (existing or {}).get("total_deaths", 0)),
            "total_quests_completed": int(total_quests_completed if total_quests_completed is not None else (existing or {}).get("total_quests_completed", 0)),
            "rooms_discovered": int(rooms_discovered if rooms_discovered is not None else (existing or {}).get("rooms_discovered", 0)),
            "gear_score": float(gear_score if gear_score is not None else (existing or {}).get("gear_score", 0.0)),
            "current_area": str(current_area if current_area is not None else (existing or {}).get("current_area", "")),
            "current_room_key": str(current_room_key if current_room_key is not None else (existing or {}).get("current_room_key", "")),
            "current_room_vnum": current_room_vnum if current_room_vnum is not None else (existing or {}).get("current_room_vnum"),
            "current_objective": str(current_objective if current_objective is not None else (existing or {}).get("current_objective", "")),
            "hp_cur": hp_cur if hp_cur is not None else (existing or {}).get("hp_cur"),
            "hp_max": hp_max if hp_max is not None else (existing or {}).get("hp_max"),
            "resource_cur": resource_cur if resource_cur is not None else (existing or {}).get("resource_cur"),
            "resource_max": resource_max if resource_max is not None else (existing or {}).get("resource_max"),
            "resource_type": str(resource_type if resource_type is not None else (existing or {}).get("resource_type", "mana")),
            "mv_cur": mv_cur if mv_cur is not None else (existing or {}).get("mv_cur"),
            "mv_max": mv_max if mv_max is not None else (existing or {}).get("mv_max"),
            "train_points": int(train_points if train_points is not None else (existing or {}).get("train_points", 0)),
            "practice_points": int(practice_points if practice_points is not None else (existing or {}).get("practice_points", 0)),
            "total_copper": int(total_copper if total_copper is not None else (existing or {}).get("total_copper", 0)),
            "stats": stats if stats is not None else (existing or {}).get("stats", {}),
            "skills": skills if skills is not None else (existing or {}).get("skills", {}),
            "equipment": equipment if equipment is not None else (existing or {}).get("equipment", []),
            "inventory": inventory if inventory is not None else (existing or {}).get("inventory", []),
            "active_quests": active_quests if active_quests is not None else (existing or {}).get("active_quests", []),
            "affects": affects if affects is not None else (existing or {}).get("affects", []),
            "explored_rooms": sorted({str(r) for r in (explored_rooms if explored_rooms is not None else (existing or {}).get("explored_rooms", [])) if str(r).strip()}),
            "capabilities": capabilities if capabilities is not None else (existing or {}).get("capabilities", {}),
            "lessons": list(lessons if lessons is not None else (existing or {}).get("lessons", []))[-100:],
            "status": str(status if status is not None else (existing or {}).get("status", "initialized")),
            "cycles_completed": int(cycles_completed if cycles_completed is not None else (existing or {}).get("cycles_completed", 0)),
            "total_commands_sent": int(total_commands_sent if total_commands_sent is not None else (existing or {}).get("total_commands_sent", 0)),
            "last_session_id": last_session_id if last_session_id is not None else (existing or {}).get("last_session_id"),
            "created_at": (existing or {}).get("created_at") or now,
            "updated_at": now,
        }
        if rooms_discovered is None and merged["explored_rooms"]:
            merged["rooms_discovered"] = max(merged["rooms_discovered"], len(merged["explored_rooms"]))
        self.conn.execute(
            """
            INSERT INTO research_characters (
                char_key, char_name, class_name, race, deity, level, target_level,
                xp_cur, xp_needed, total_xp_gained, total_kills, total_deaths,
                total_quests_completed, rooms_discovered, gear_score,
                current_area, current_room_key, current_room_vnum, current_objective,
                hp_cur, hp_max, resource_cur, resource_max, resource_type, mv_cur, mv_max,
                train_points, practice_points, total_copper,
                stats_json, skills_json, equipment_json, inventory_json,
                active_quests_json, affects_json, explored_rooms_json, capabilities_json, lessons_json,
                status, cycles_completed, total_commands_sent, last_session_id, created_at, updated_at
            ) VALUES (
                ?, ?, ?, ?, ?, ?, ?,
                ?, ?, ?, ?, ?,
                ?, ?, ?,
                ?, ?, ?, ?,
                ?, ?, ?, ?, ?, ?, ?,
                ?, ?, ?,
                ?, ?, ?, ?,
                ?, ?, ?, ?, ?,
                ?, ?, ?, ?, ?, ?
            )
            ON CONFLICT(char_key) DO UPDATE SET
                char_name = excluded.char_name,
                class_name = excluded.class_name,
                race = excluded.race,
                deity = excluded.deity,
                level = excluded.level,
                target_level = excluded.target_level,
                xp_cur = excluded.xp_cur,
                xp_needed = excluded.xp_needed,
                total_xp_gained = excluded.total_xp_gained,
                total_kills = excluded.total_kills,
                total_deaths = excluded.total_deaths,
                total_quests_completed = excluded.total_quests_completed,
                rooms_discovered = excluded.rooms_discovered,
                gear_score = excluded.gear_score,
                current_area = excluded.current_area,
                current_room_key = excluded.current_room_key,
                current_room_vnum = excluded.current_room_vnum,
                current_objective = excluded.current_objective,
                hp_cur = excluded.hp_cur,
                hp_max = excluded.hp_max,
                resource_cur = excluded.resource_cur,
                resource_max = excluded.resource_max,
                resource_type = excluded.resource_type,
                mv_cur = excluded.mv_cur,
                mv_max = excluded.mv_max,
                train_points = excluded.train_points,
                practice_points = excluded.practice_points,
                total_copper = excluded.total_copper,
                stats_json = excluded.stats_json,
                skills_json = excluded.skills_json,
                equipment_json = excluded.equipment_json,
                inventory_json = excluded.inventory_json,
                active_quests_json = excluded.active_quests_json,
                affects_json = excluded.affects_json,
                explored_rooms_json = excluded.explored_rooms_json,
                capabilities_json = excluded.capabilities_json,
                lessons_json = excluded.lessons_json,
                status = excluded.status,
                cycles_completed = excluded.cycles_completed,
                total_commands_sent = excluded.total_commands_sent,
                last_session_id = excluded.last_session_id,
                updated_at = excluded.updated_at
            """,
            (
                merged["char_key"], merged["char_name"], merged["class_name"], merged["race"], merged["deity"],
                merged["level"], merged["target_level"], merged["xp_cur"], merged["xp_needed"],
                merged["total_xp_gained"], merged["total_kills"], merged["total_deaths"],
                merged["total_quests_completed"], merged["rooms_discovered"], merged["gear_score"],
                merged["current_area"], merged["current_room_key"], merged["current_room_vnum"], merged["current_objective"],
                merged["hp_cur"], merged["hp_max"], merged["resource_cur"], merged["resource_max"], merged["resource_type"],
                merged["mv_cur"], merged["mv_max"], merged["train_points"], merged["practice_points"], merged["total_copper"],
                json.dumps(merged["stats"], sort_keys=True),
                json.dumps(merged["skills"], sort_keys=True),
                json.dumps(merged["equipment"]),
                json.dumps(merged["inventory"]),
                json.dumps(merged["active_quests"]),
                json.dumps(merged["affects"]),
                json.dumps(merged["explored_rooms"]),
                json.dumps(merged["capabilities"], sort_keys=True),
                json.dumps(merged["lessons"]),
                merged["status"], merged["cycles_completed"], merged["total_commands_sent"],
                merged["last_session_id"], merged["created_at"], merged["updated_at"],
            ),
        )
        self.conn.commit()
        return self.get_research_character(char_key) or merged

    def _hydrate_research_character(self, row: Any) -> dict[str, Any]:
        d = dict(row)
        for src_k, dst_k, default in (
            ("stats_json", "stats", {}),
            ("skills_json", "skills", {}),
            ("equipment_json", "equipment", []),
            ("inventory_json", "inventory", []),
            ("active_quests_json", "active_quests", []),
            ("affects_json", "affects", []),
            ("explored_rooms_json", "explored_rooms", []),
            ("capabilities_json", "capabilities", {}),
            ("lessons_json", "lessons", []),
        ):
            d[dst_k] = self._decode_json_field(d.get(src_k), default)
        return d

    def get_research_character(self, char_name_or_key: str) -> Optional[dict[str, Any]]:
        key = str(char_name_or_key or "").strip().lower()
        if not key:
            return None
        row = self.conn.execute(
            "SELECT * FROM research_characters WHERE char_key = ?",
            (key,),
        ).fetchone()
        return self._hydrate_research_character(row) if row else None

    def list_research_characters(self, *, limit: int = 100) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM research_characters ORDER BY updated_at DESC LIMIT ?",
            (max(1, int(limit)),),
        ).fetchall()
        return [self._hydrate_research_character(r) for r in rows]

    def record_progression_step(
        self,
        char_name: str,
        *,
        session_id: Optional[str],
        cycle_num: int,
        objective_kind: str,
        objective_target: str = "",
        score: float = 0.0,
        rationale: str = "",
        strategy_key: str = "",
        level_before: Optional[int] = None,
        level_after: Optional[int] = None,
        xp_before: Optional[int] = None,
        xp_after: Optional[int] = None,
        xp_delta: int = 0,
        room_before: Optional[str] = None,
        room_after: Optional[str] = None,
        area_name: str = "",
        commands: Optional[list[str]] = None,
        outcome: str = "attempted",
        duration_sec: float = 0.0,
        state_diff: Optional[dict[str, Any]] = None,
        raw_excerpt: str = "",
        provenance: str = "unverified",
    ) -> int:
        if provenance not in VALID_RESEARCH_EVIDENCE_PROVENANCES:
            raise ValueError(
                f"Invalid progression provenance {provenance!r}; synthetic/simulated evidence is forbidden."
            )
        if outcome not in VALID_PROGRESSION_OUTCOMES:
            raise ValueError(f"Invalid progression outcome: {outcome!r}")
        char_key = self._normalize_char_key(char_name)
        now = utc_now_iso()
        cur = self.conn.execute(
            """
            INSERT INTO research_progression_log (
                char_key, session_id, cycle_num, objective_kind, objective_target,
                score, rationale, strategy_key, level_before, level_after,
                xp_before, xp_after, xp_delta, room_before, room_after, area_name,
                commands_json, outcome, duration_sec, state_diff_json, raw_excerpt,
                provenance, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                char_key, session_id, int(cycle_num), str(objective_kind), str(objective_target),
                float(score), str(rationale), str(strategy_key), level_before, level_after,
                xp_before, xp_after, int(xp_delta), room_before, room_after, str(area_name),
                json.dumps(list(commands or [])), outcome, float(duration_sec),
                json.dumps(state_diff or {}, sort_keys=True), str(raw_excerpt)[:1500],
                provenance, now,
            ),
        )
        self.conn.commit()
        return int(cur.lastrowid or 0)

    def list_progression_steps(
        self, char_name_or_key: str, *, limit: int = 100
    ) -> list[dict[str, Any]]:
        key = self._normalize_char_key(char_name_or_key)
        rows = self.conn.execute(
            "SELECT * FROM research_progression_log WHERE char_key = ? ORDER BY id DESC LIMIT ?",
            (key, max(1, int(limit))),
        ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            d["commands"] = self._decode_json_field(d.get("commands_json"), [])
            d["state_diff"] = self._decode_json_field(d.get("state_diff_json"), {})
            out.append(d)
        return out

    def upsert_research_hypothesis(
        self,
        hypothesis_id: str,
        *,
        entity_type: str,
        entity_name: str,
        field_name: str,
        statement: str,
        char_key: Optional[str] = None,
        expected_value: str = "",
        documented_value: str = "",
        documented_source: str = "",
        test_commands: Optional[list[str]] = None,
        evidence_tier: str = "hypothesis",
        supporting_count: int = 0,
        contradicting_count: int = 0,
        inconclusive_count: int = 0,
        min_confirmations: int = 3,
        confidence: float = 0.0,
        observations: Optional[list[dict[str, Any]]] = None,
        contradiction_id: Optional[int] = None,
        uncertainty_notes: str = "",
        resolution_note: str = "",
        status: str = "open",
    ) -> dict[str, Any]:
        if evidence_tier not in VALID_EVIDENCE_TIERS:
            raise ValueError(f"Invalid evidence_tier: {evidence_tier!r}")
        if status not in VALID_HYPOTHESIS_STATUSES:
            raise ValueError(f"Invalid hypothesis status: {status!r}")
        min_req = max(2, int(min_confirmations))
        if evidence_tier == "verified_mechanic" and (int(supporting_count) < min_req or int(contradicting_count) > 0):
            raise ValueError(
                f"Cannot promote hypothesis {hypothesis_id!r} to 'verified_mechanic' "
                f"(supporting={supporting_count}, required={min_req}, contradicting={contradicting_count})."
            )
        norm_ck = str(char_key).strip().lower() if char_key else None
        now = utc_now_iso()
        existing = self.get_research_hypothesis(hypothesis_id)
        created_at = (existing or {}).get("created_at") or now
        self.conn.execute(
            """
            INSERT INTO research_hypotheses (
                hypothesis_id, char_key, entity_type, entity_name, field_name, statement,
                expected_value, documented_value, documented_source, test_commands_json,
                evidence_tier, supporting_count, contradicting_count, inconclusive_count,
                min_confirmations, confidence, observations_json, contradiction_id,
                uncertainty_notes, resolution_note, status, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(hypothesis_id) DO UPDATE SET
                statement = excluded.statement,
                expected_value = excluded.expected_value,
                documented_value = excluded.documented_value,
                documented_source = excluded.documented_source,
                test_commands_json = excluded.test_commands_json,
                evidence_tier = excluded.evidence_tier,
                supporting_count = excluded.supporting_count,
                contradicting_count = excluded.contradicting_count,
                inconclusive_count = excluded.inconclusive_count,
                min_confirmations = excluded.min_confirmations,
                confidence = excluded.confidence,
                observations_json = excluded.observations_json,
                contradiction_id = COALESCE(excluded.contradiction_id, research_hypotheses.contradiction_id),
                uncertainty_notes = excluded.uncertainty_notes,
                resolution_note = excluded.resolution_note,
                status = excluded.status,
                updated_at = excluded.updated_at
            """,
            (
                str(hypothesis_id), norm_ck, str(entity_type), str(entity_name), str(field_name),
                str(statement), str(expected_value), str(documented_value), str(documented_source),
                json.dumps(list(test_commands or [])), evidence_tier,
                int(supporting_count), int(contradicting_count), int(inconclusive_count),
                min_req, float(confidence), json.dumps(list(observations or [])),
                contradiction_id, str(uncertainty_notes), str(resolution_note),
                status, created_at, now,
            ),
        )
        self.conn.commit()
        return self.get_research_hypothesis(hypothesis_id) or {}

    def _hydrate_hypothesis(self, row: Any) -> dict[str, Any]:
        d = dict(row)
        d["test_commands"] = self._decode_json_field(d.get("test_commands_json"), [])
        d["observations"] = self._decode_json_field(d.get("observations_json"), [])
        return d

    def get_research_hypothesis(self, hypothesis_id: str) -> Optional[dict[str, Any]]:
        row = self.conn.execute(
            "SELECT * FROM research_hypotheses WHERE hypothesis_id = ?",
            (str(hypothesis_id),),
        ).fetchone()
        return self._hydrate_hypothesis(row) if row else None

    def list_research_hypotheses(
        self,
        *,
        status: Optional[str] = None,
        char_key: Optional[str] = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if status is not None:
            clauses.append("status = ?")
            params.append(status)
        if char_key is not None:
            clauses.append("(char_key = ? OR char_key IS NULL)")
            params.append(char_key.strip().lower())
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(max(1, int(limit)))
        rows = self.conn.execute(
            f"SELECT * FROM research_hypotheses {where} ORDER BY updated_at DESC LIMIT ?",
            tuple(params),
        ).fetchall()
        return [self._hydrate_hypothesis(r) for r in rows]

    def upsert_research_strategy_stat(
        self,
        char_name: str,
        *,
        class_race_key: str,
        level_band: str,
        strategy_key: str,
        objective_kind: str,
        attempts: int,
        successes: int,
        failures: int,
        deaths: int,
        total_xp_gained: int,
        total_duration_sec: float,
        avg_xp_per_min: float,
        success_rate: float,
        adaptive_score: float,
        last_outcome: str,
        last_lesson: str = "",
        cooldown_until_iso: Optional[str] = None,
    ) -> dict[str, Any]:
        char_key = self._normalize_char_key(char_name)
        now = utc_now_iso()
        self.conn.execute(
            """
            INSERT INTO research_strategy_stats (
                char_key, class_race_key, level_band, strategy_key, objective_kind,
                attempts, successes, failures, deaths, total_xp_gained,
                total_duration_sec, avg_xp_per_min, success_rate, adaptive_score,
                last_outcome, last_lesson, cooldown_until_iso, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(char_key, level_band, strategy_key) DO UPDATE SET
                class_race_key = excluded.class_race_key,
                objective_kind = excluded.objective_kind,
                attempts = excluded.attempts,
                successes = excluded.successes,
                failures = excluded.failures,
                deaths = excluded.deaths,
                total_xp_gained = excluded.total_xp_gained,
                total_duration_sec = excluded.total_duration_sec,
                avg_xp_per_min = excluded.avg_xp_per_min,
                success_rate = excluded.success_rate,
                adaptive_score = excluded.adaptive_score,
                last_outcome = excluded.last_outcome,
                last_lesson = excluded.last_lesson,
                cooldown_until_iso = excluded.cooldown_until_iso,
                updated_at = excluded.updated_at
            """,
            (
                char_key, str(class_race_key), str(level_band), str(strategy_key), str(objective_kind),
                int(attempts), int(successes), int(failures), int(deaths), int(total_xp_gained),
                float(total_duration_sec), float(avg_xp_per_min), float(success_rate), float(adaptive_score),
                str(last_outcome), str(last_lesson), cooldown_until_iso, now,
            ),
        )
        self.conn.commit()
        row = self.conn.execute(
            "SELECT * FROM research_strategy_stats WHERE char_key = ? AND level_band = ? AND strategy_key = ?",
            (char_key, str(level_band), str(strategy_key)),
        ).fetchone()
        return dict(row) if row else {}

    def list_research_strategy_stats(
        self,
        *,
        char_key: Optional[str] = None,
        level_band: Optional[str] = None,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if char_key is not None:
            clauses.append("char_key = ?")
            params.append(char_key.strip().lower())
        if level_band is not None:
            clauses.append("level_band = ?")
            params.append(str(level_band))
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(max(1, int(limit)))
        rows = self.conn.execute(
            f"SELECT * FROM research_strategy_stats {where} ORDER BY adaptive_score DESC, attempts DESC LIMIT ?",
            tuple(params),
        ).fetchall()
        return [dict(r) for r in rows]

    def record_raw_research_observation(
        self,
        char_name: str,
        *,
        session_id: Optional[str],
        category: str,
        command: str,
        raw_ansi: str,
        plain_text: str,
        room_key: str = "",
        room_vnum: Optional[int] = None,
        area_name: str = "",
        parsed_summary: Optional[dict[str, Any]] = None,
        used_for_decision: bool = False,
        provenance: str = "live_observation",
    ) -> int:
        if provenance not in VALID_RESEARCH_EVIDENCE_PROVENANCES:
            raise ValueError(
                f"Invalid raw observation provenance {provenance!r}; synthetic/simulated evidence is forbidden."
            )
        char_key = self._normalize_char_key(char_name)
        now = utc_now_iso()
        cur = self.conn.execute(
            """
            INSERT INTO research_raw_observations (
                char_key, session_id, category, command, room_key, room_vnum, area_name,
                raw_ansi, plain_text, parsed_summary_json, used_for_decision, provenance, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                char_key, session_id, str(category or "unclassified"), str(command),
                str(room_key or ""), room_vnum, str(area_name or ""),
                str(raw_ansi), str(plain_text), json.dumps(parsed_summary or {}, sort_keys=True),
                1 if used_for_decision else 0, provenance, now,
            ),
        )
        self.conn.commit()
        return int(cur.lastrowid or 0)

    def list_raw_research_observations(
        self,
        *,
        char_key: Optional[str] = None,
        category: Optional[str] = None,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if char_key is not None:
            clauses.append("char_key = ?")
            params.append(char_key.strip().lower())
        if category is not None:
            clauses.append("category = ?")
            params.append(str(category))
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(max(1, int(limit)))
        rows = self.conn.execute(
            f"SELECT * FROM research_raw_observations {where} ORDER BY id DESC LIMIT ?",
            tuple(params),
        ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            d["parsed_summary"] = self._decode_json_field(d.get("parsed_summary_json"), {})
            d["used_for_decision"] = bool(d.get("used_for_decision"))
            out.append(d)
        return out

    # ── Unified World Adjacency & Cartobot Web Persistence Helpers ───────────

    def get_unified_adjacency(
        self,
        *,
        include_cartobot: bool = True,
        include_unverified: bool = True,
    ) -> tuple[dict[str, list[dict[str, Any]]], dict[str, dict[str, Any]]]:
        """Build cached unified `(adj_by_from_key, room_meta_by_key)` across local + Cartobot anchors.

        Verified local edges (`verified = 1`) ALWAYS come first (`requires_live_verification = False`).
        Cartobot web edges are tagged `edge_source = 'cartobot_web'` and
        `requires_live_verification = True` and NEVER overwrite or masquerade as live-verified exits.
        """
        cache_key = (bool(include_cartobot), bool(include_unverified))
        cached = self._unified_edges_cache.get(cache_key)
        if cached is not None and cached[0] == self._edges_version:
            return cached[1], cached[2]

        room_rows = self.conn.execute(
            """
            SELECT r.room_key, r.vnum, r.title, r.area, r.mobs_seen_json,
                   r.dangerous, r.aggro_on_entry, r.is_trap_pocket, r.is_hub_room,
                   r.visited, r.provenance, r.verification_status, r.cartobot_flags, r.cartobot_visits,
                   r.quarantined_until_utc AS room_quarantined_until_utc,
                   a.rec_min_level, a.avg_mob_level,
                   a.recall_policy, a.escape_behavior,
                   a.quarantined_until_utc AS area_quarantined_until_utc
            FROM rooms r
            LEFT JOIN areas a ON LOWER(r.area) = LOWER(a.name)
            """
        ).fetchall()

        room_meta: dict[str, dict[str, Any]] = {}
        vnum_to_best_key: dict[int, tuple[int, str]] = {}
        for r in room_rows:
            rk = str(r["room_key"])
            title_low = str(r["title"] or "").lower()
            mobs_low = str(r["mobs_seen_json"] or "").lower()
            prov = str(r["provenance"] or "live_observation")
            cb_flags = str(r["cartobot_flags"] or "").strip().lower()
            is_healer = "healer" in cb_flags
            is_nofight = "no-fight" in cb_flags
            room_meta[rk] = {
                "vnum": r["vnum"],
                "title": r["title"],
                "area": r["area"],
                "dangerous": int(r["dangerous"] or 0),
                "aggro_on_entry": int(r["aggro_on_entry"] or 0),
                "is_trap_pocket": int(r["is_trap_pocket"] or 0),
                "is_hub_room": int(r["is_hub_room"] or 0),
                "is_healer": is_healer,
                "is_no_fight": is_nofight,
                "cartobot_flags": cb_flags,
                "cartobot_visits": r["cartobot_visits"],
                "visited": int(r["visited"] or 0),
                "provenance": prov,
                "verification_status": str(r["verification_status"] or "verified"),
                "room_quarantined_until_utc": r["room_quarantined_until_utc"],
                "rec_min_level": r["rec_min_level"],
                "avg_mob_level": r["avg_mob_level"],
                "recall_policy": r["recall_policy"] or "unknown",
                "escape_behavior": r["escape_behavior"] or "unknown",
                "area_quarantined_until_utc": r["area_quarantined_until_utc"],
                "is_yigos": ("yigos" in title_low) or ("yigos" in mobs_low),
                "is_virtual_cartobot": False,
            }
            if r["vnum"] is not None:
                v_int = int(r["vnum"])
                prio = 3 if int(r["visited"] or 0) == 1 else (2 if prov != "cartobot_web" else 1)
                prev_p = vnum_to_best_key.get(v_int)
                if prev_p is None or prio > prev_p[0]:
                    vnum_to_best_key[v_int] = (prio, rk)

        area_levels_cache: dict[str, tuple[Optional[int], Optional[int], Optional[float]]] = {}
        for ar in self.conn.execute(
            "SELECT name, rec_min_level, avg_mob_level, quarantined_until_utc FROM areas"
        ).fetchall():
            area_levels_cache[str(ar["name"]).strip().lower()] = (
                ar["rec_min_level"],
                ar["avg_mob_level"],
                ar["quarantined_until_utc"],
            )

        if include_cartobot:
            cb_rows = self.conn.execute(
                "SELECT vnum, name, area, flags, visits FROM cartobot_rooms"
            ).fetchall()
            for cr in cb_rows:
                v_int = int(cr["vnum"])
                cb_flags = str(cr["flags"] or "").strip().lower()
                if v_int in vnum_to_best_key:
                    rk_existing = vnum_to_best_key[v_int][1]
                    if cb_flags and not room_meta[rk_existing].get("cartobot_flags"):
                        room_meta[rk_existing]["cartobot_flags"] = cb_flags
                        room_meta[rk_existing]["is_healer"] = room_meta[rk_existing]["is_healer"] or ("healer" in cb_flags)
                        room_meta[rk_existing]["is_no_fight"] = room_meta[rk_existing]["is_no_fight"] or ("no-fight" in cb_flags)
                    if room_meta[rk_existing].get("cartobot_visits") is None:
                        room_meta[rk_existing]["cartobot_visits"] = cr["visits"]
                    continue
                rk_cb = f"{v_int}::{cr['name']}::{cr['area']}"
                vnum_to_best_key[v_int] = (1, rk_cb)
                al_info = area_levels_cache.get(str(cr["area"] or "").strip().lower(), (None, None, None))
                room_meta[rk_cb] = {
                    "vnum": v_int,
                    "title": cr["name"],
                    "area": cr["area"],
                    "dangerous": 0,
                    "aggro_on_entry": 0,
                    "is_trap_pocket": 0,
                    "is_hub_room": 1 if ("no-fight" in cb_flags and "healer" in cb_flags) else 0,
                    "is_healer": "healer" in cb_flags,
                    "is_no_fight": "no-fight" in cb_flags,
                    "cartobot_flags": cb_flags,
                    "cartobot_visits": cr["visits"],
                    "visited": 0,
                    "provenance": "cartobot_web",
                    "verification_status": "unverified",
                    "room_quarantined_until_utc": None,
                    "rec_min_level": al_info[0],
                    "avg_mob_level": al_info[1],
                    "recall_policy": "unknown",
                    "escape_behavior": "unknown",
                    "area_quarantined_until_utc": al_info[2],
                    "is_yigos": "yigos" in str(cr["name"] or "").lower(),
                    "is_virtual_cartobot": True,
                }

        adj: dict[str, list[dict[str, Any]]] = {}
        seen_from_dir: set[tuple[str, str]] = set()

        edge_query = """
            SELECT from_room_key, direction, to_room_key, to_vnum, is_closed, is_locked, blocked_reason,
                   failure_category, failure_reason, failure_ts_utc, failure_cooldown_until_utc,
                   failure_count, is_permanent, required_condition_json, failure_context_json,
                   last_probe_ts_utc, walked_count, one_way, climb_skill, requires_fly,
                   verified, provenance, verification_status, cartobot_locked
            FROM room_exits
            WHERE to_room_key IS NOT NULL
        """
        if not include_unverified:
            edge_query += " AND verified = 1"

        for er in self.conn.execute(edge_query).fetchall():
            fk = str(er["from_room_key"])
            tk = str(er["to_room_key"])
            d_low = str(er["direction"] or "").strip().lower()
            to_meta = room_meta.get(tk) or {}
            is_ver = bool(int(er["verified"] or 0) == 1)
            e_prov = str(er["provenance"] or ("live_observation" if is_ver else "unverified"))
            edge_dict = {
                "from_room_key": fk,
                "direction": d_low,
                "to_room_key": tk,
                "to_vnum": er["to_vnum"],
                "is_closed": er["is_closed"],
                "is_locked": er["is_locked"],
                "blocked_reason": er["blocked_reason"],
                "failure_category": er["failure_category"],
                "failure_reason": er["failure_reason"],
                "failure_ts_utc": er["failure_ts_utc"],
                "failure_cooldown_until_utc": er["failure_cooldown_until_utc"],
                "failure_count": er["failure_count"],
                "is_permanent": er["is_permanent"],
                "required_condition_json": er["required_condition_json"],
                "failure_context_json": er["failure_context_json"],
                "last_probe_ts_utc": er["last_probe_ts_utc"],
                "walked_count": int(er["walked_count"] or 0),
                "one_way": int(er["one_way"] or 0),
                "climb_skill": int(er["climb_skill"] or 0),
                "requires_fly": int(er["requires_fly"] or 0),
                "verified": 1 if is_ver else 0,
                "edge_source": "live_verified" if is_ver else e_prov,
                "requires_live_verification": not is_ver,
                "cartobot_locked": int(er["cartobot_locked"] or 0),
                "to_area": to_meta.get("area"),
                "to_dangerous": to_meta.get("dangerous", 0),
                "to_aggro_on_entry": to_meta.get("aggro_on_entry", 0),
                "to_is_trap_pocket": to_meta.get("is_trap_pocket", 0),
                "to_cartobot_flags": to_meta.get("cartobot_flags", ""),
                "to_room_quarantined_until_utc": to_meta.get("room_quarantined_until_utc"),
                "to_area_quarantined_until_utc": to_meta.get("area_quarantined_until_utc"),
                "to_rec_min_level": to_meta.get("rec_min_level"),
                "to_avg_mob_level": to_meta.get("avg_mob_level"),
            }
            adj.setdefault(fk, []).append(edge_dict)
            seen_from_dir.add((fk, d_low))

        if include_cartobot and include_unverified:
            ce_rows = self.conn.execute(
                """
                SELECT from_vnum, direction, to_vnum, is_locked, is_incomplete, conflict_status
                FROM cartobot_exits
                WHERE to_vnum IS NOT NULL
                """
            ).fetchall()
            for ce in ce_rows:
                fv = int(ce["from_vnum"])
                tv = int(ce["to_vnum"])
                d_low = str(ce["direction"] or "").strip().lower()
                fk_pair = vnum_to_best_key.get(fv)
                tk_pair = vnum_to_best_key.get(tv)
                if fk_pair is None or tk_pair is None:
                    continue
                fk = fk_pair[1]
                tk = tk_pair[1]
                if (fk, d_low) in seen_from_dir:
                    continue
                to_meta = room_meta.get(tk) or {}
                edge_dict = {
                    "from_room_key": fk,
                    "direction": d_low,
                    "to_room_key": tk,
                    "to_vnum": tv,
                    "is_closed": 1 if int(ce["is_locked"] or 0) == 1 else 0,
                    "is_locked": int(ce["is_locked"] or 0),
                    "blocked_reason": "locked_cartobot" if int(ce["is_locked"] or 0) == 1 else None,
                    "failure_category": "locked_door" if int(ce["is_locked"] or 0) == 1 else None,
                    "failure_reason": None,
                    "failure_ts_utc": None,
                    "failure_cooldown_until_utc": None,
                    "failure_count": 0,
                    "is_permanent": 0,
                    "required_condition_json": None,
                    "failure_context_json": None,
                    "last_probe_ts_utc": None,
                    "walked_count": 0,
                    "one_way": 0,
                    "climb_skill": 0,
                    "requires_fly": 0,
                    "verified": 0,
                    "edge_source": "cartobot_web",
                    "requires_live_verification": True,
                    "cartobot_locked": int(ce["is_locked"] or 0),
                    "to_area": to_meta.get("area"),
                    "to_dangerous": to_meta.get("dangerous", 0),
                    "to_aggro_on_entry": to_meta.get("aggro_on_entry", 0),
                    "to_is_trap_pocket": to_meta.get("is_trap_pocket", 0),
                    "to_cartobot_flags": to_meta.get("cartobot_flags", ""),
                    "to_room_quarantined_until_utc": to_meta.get("room_quarantined_until_utc"),
                    "to_area_quarantined_until_utc": to_meta.get("area_quarantined_until_utc"),
                    "to_rec_min_level": to_meta.get("rec_min_level"),
                    "to_avg_mob_level": to_meta.get("avg_mob_level"),
                }
                adj.setdefault(fk, []).append(edge_dict)
                seen_from_dir.add((fk, d_low))

        self._unified_edges_cache[cache_key] = (self._edges_version, adj, room_meta)
        return adj, room_meta

    def record_cartobot_snapshot(
        self,
        snapshot_id: str,
        *,
        base_url: str,
        content_sha256: str,
        status: str,
        source_state_ts: Optional[str] = None,
        etags: Optional[dict[str, str]] = None,
        stats: Optional[dict[str, Any]] = None,
        error: Optional[str] = None,
    ) -> dict[str, Any]:
        now = utc_now_iso()
        self.conn.execute(
            """
            INSERT INTO cartobot_snapshots (
                snapshot_id, base_url, fetched_at_utc, source_state_ts,
                content_sha256, etags_json, stats_json, status, error
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(snapshot_id) DO UPDATE SET
                fetched_at_utc = excluded.fetched_at_utc,
                source_state_ts = COALESCE(excluded.source_state_ts, cartobot_snapshots.source_state_ts),
                content_sha256 = excluded.content_sha256,
                etags_json = excluded.etags_json,
                stats_json = excluded.stats_json,
                status = excluded.status,
                error = excluded.error
            """,
            (
                str(snapshot_id),
                str(base_url),
                now,
                source_state_ts,
                str(content_sha256),
                json.dumps(etags or {}, sort_keys=True),
                json.dumps(stats or {}, sort_keys=True),
                str(status),
                error,
            ),
        )
        self.conn.commit()
        return self.get_latest_cartobot_snapshot() or {}

    def get_latest_cartobot_snapshot(self, *, ok_only: bool = False) -> Optional[dict[str, Any]]:
        sql = "SELECT * FROM cartobot_snapshots"
        if ok_only:
            sql += " WHERE status IN ('imported', 'unchanged', 'ok')"
        sql += " ORDER BY fetched_at_utc DESC, rowid DESC LIMIT 1"
        row = self.conn.execute(sql).fetchone()
        if not row:
            return None
        d = dict(row)
        d["etags"] = self._decode_json_field(d.get("etags_json"), {})
        d["stats"] = self._decode_json_field(d.get("stats_json"), {})
        return d

    def upsert_cartobot_area(
        self,
        *,
        area: str,
        slug: Optional[str] = None,
        vnum_min: Optional[int] = None,
        vnum_max: Optional[int] = None,
        room_count: int = 0,
        unexplored_exits: int = 0,
        danger_rooms: int = 0,
        status_text: str = "",
        dot_url: Optional[str] = None,
        html_url: Optional[str] = None,
        snapshot_id: Optional[str] = None,
        commit: bool = False,
    ) -> None:
        now = utc_now_iso()
        self.conn.execute(
            """
            INSERT INTO cartobot_areas (
                area, slug, vnum_min, vnum_max, room_count, unexplored_exits,
                danger_rooms, status_text, dot_url, html_url, snapshot_id, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(area) DO UPDATE SET
                slug = COALESCE(excluded.slug, cartobot_areas.slug),
                vnum_min = COALESCE(excluded.vnum_min, cartobot_areas.vnum_min),
                vnum_max = COALESCE(excluded.vnum_max, cartobot_areas.vnum_max),
                room_count = excluded.room_count,
                unexplored_exits = excluded.unexplored_exits,
                danger_rooms = excluded.danger_rooms,
                status_text = excluded.status_text,
                dot_url = COALESCE(excluded.dot_url, cartobot_areas.dot_url),
                html_url = COALESCE(excluded.html_url, cartobot_areas.html_url),
                snapshot_id = excluded.snapshot_id,
                updated_at = excluded.updated_at
            """,
            (
                str(area).strip(),
                slug,
                vnum_min,
                vnum_max,
                int(room_count),
                int(unexplored_exits),
                int(danger_rooms),
                str(status_text or ""),
                dot_url,
                html_url,
                snapshot_id,
                now,
            ),
        )
        if commit:
            self.conn.commit()

    def upsert_cartobot_room(
        self,
        *,
        vnum: int,
        name: str,
        area: str,
        area_slug: Optional[str] = None,
        flags: str = "",
        visits: int = 0,
        raw_exits: str = "",
        snapshot_id: Optional[str] = None,
        reconciled_status: str = "cartobot_only",
        commit: bool = False,
    ) -> None:
        now = utc_now_iso()
        self.conn.execute(
            """
            INSERT INTO cartobot_rooms (
                vnum, name, area, area_slug, flags, visits, raw_exits,
                snapshot_id, reconciled_status, reconciled_at_utc
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(vnum) DO UPDATE SET
                name = excluded.name,
                area = excluded.area,
                area_slug = COALESCE(excluded.area_slug, cartobot_rooms.area_slug),
                flags = excluded.flags,
                visits = excluded.visits,
                raw_exits = excluded.raw_exits,
                snapshot_id = excluded.snapshot_id,
                reconciled_status = CASE
                    WHEN cartobot_rooms.reconciled_status = 'verified_live' THEN 'verified_live'
                    ELSE excluded.reconciled_status
                END,
                reconciled_at_utc = excluded.reconciled_at_utc
            """,
            (
                int(vnum),
                str(name).strip(),
                str(area).strip(),
                area_slug,
                str(flags or "").strip(),
                int(visits),
                str(raw_exits or "").strip(),
                snapshot_id,
                str(reconciled_status or "cartobot_only"),
                now,
            ),
        )
        if commit:
            self.conn.commit()

    def upsert_cartobot_exit(
        self,
        *,
        from_vnum: int,
        direction: str,
        to_vnum: Optional[int] = None,
        is_locked: bool = False,
        is_incomplete: bool = False,
        raw_token: str = "",
        conflict_status: str = "unverified",
        local_verified: bool = False,
        commit: bool = False,
    ) -> None:
        now = utc_now_iso() if local_verified else None
        self.conn.execute(
            """
            INSERT INTO cartobot_exits (
                from_vnum, direction, to_vnum, is_locked, is_incomplete,
                raw_token, conflict_status, local_verified, last_verified_ts
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(from_vnum, direction) DO UPDATE SET
                to_vnum = excluded.to_vnum,
                is_locked = excluded.is_locked,
                is_incomplete = excluded.is_incomplete,
                raw_token = excluded.raw_token,
                conflict_status = CASE
                    WHEN cartobot_exits.local_verified = 1 THEN cartobot_exits.conflict_status
                    ELSE excluded.conflict_status
                END,
                local_verified = MAX(cartobot_exits.local_verified, excluded.local_verified),
                last_verified_ts = COALESCE(excluded.last_verified_ts, cartobot_exits.last_verified_ts)
            """,
            (
                int(from_vnum),
                str(direction).strip().lower(),
                int(to_vnum) if to_vnum is not None else None,
                1 if is_locked else 0,
                1 if is_incomplete else 0,
                str(raw_token or ""),
                str(conflict_status or "unverified"),
                1 if local_verified else 0,
                now,
            ),
        )
        if commit:
            self.conn.commit()

    def upsert_cartobot_mob(
        self,
        *,
        mob_key: str,
        mob_line: str,
        keyword: Optional[str] = None,
        kill_level: Optional[int] = None,
        wins: int = 0,
        flees: int = 0,
        deaths: int = 0,
        notes: str = "",
        guessed_areas: Optional[list[str]] = None,
        snapshot_id: Optional[str] = None,
        commit: bool = False,
    ) -> None:
        now = utc_now_iso()
        self.conn.execute(
            """
            INSERT INTO cartobot_mobs (
                mob_key, mob_line, keyword, kill_level, wins, flees, deaths,
                notes, guessed_areas_json, snapshot_id, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(mob_key) DO UPDATE SET
                mob_line = excluded.mob_line,
                keyword = COALESCE(excluded.keyword, cartobot_mobs.keyword),
                kill_level = COALESCE(excluded.kill_level, cartobot_mobs.kill_level),
                wins = excluded.wins,
                flees = excluded.flees,
                deaths = excluded.deaths,
                notes = CASE WHEN excluded.notes != '' THEN excluded.notes ELSE cartobot_mobs.notes END,
                guessed_areas_json = CASE
                    WHEN excluded.guessed_areas_json != '[]' THEN excluded.guessed_areas_json
                    ELSE cartobot_mobs.guessed_areas_json
                END,
                snapshot_id = excluded.snapshot_id,
                updated_at = excluded.updated_at
            """,
            (
                str(mob_key),
                str(mob_line),
                keyword,
                int(kill_level) if kill_level is not None else None,
                int(wins),
                int(flees),
                int(deaths),
                str(notes or ""),
                json.dumps(sorted({str(a).strip() for a in (guessed_areas or []) if str(a).strip()})),
                snapshot_id,
                now,
            ),
        )
        if commit:
            self.conn.commit()

    def upsert_cartobot_item(
        self,
        *,
        item_key: str,
        item_name: str,
        how_obtained: Optional[str] = None,
        mob_source: Optional[str] = None,
        area_name: Optional[str] = None,
        room_vnum: Optional[int] = None,
        room_title: Optional[str] = None,
        price_text: Optional[str] = None,
        price_copper: Optional[int] = None,
        loot_count: Optional[int] = None,
        identified_text: Optional[str] = None,
        structured_stats: Optional[dict[str, Any]] = None,
        snapshot_id: Optional[str] = None,
        commit: bool = False,
    ) -> None:
        now = utc_now_iso()
        self.conn.execute(
            """
            INSERT INTO cartobot_items (
                item_key, item_name, how_obtained, mob_source, area_name,
                room_vnum, room_title, price_text, price_copper, loot_count,
                identified_text, structured_stats_json, snapshot_id, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(item_key) DO UPDATE SET
                how_obtained = COALESCE(excluded.how_obtained, cartobot_items.how_obtained),
                mob_source = COALESCE(excluded.mob_source, cartobot_items.mob_source),
                area_name = COALESCE(excluded.area_name, cartobot_items.area_name),
                room_vnum = COALESCE(excluded.room_vnum, cartobot_items.room_vnum),
                room_title = COALESCE(excluded.room_title, cartobot_items.room_title),
                price_text = COALESCE(excluded.price_text, cartobot_items.price_text),
                price_copper = COALESCE(excluded.price_copper, cartobot_items.price_copper),
                loot_count = COALESCE(excluded.loot_count, cartobot_items.loot_count),
                identified_text = COALESCE(excluded.identified_text, cartobot_items.identified_text),
                structured_stats_json = CASE
                    WHEN excluded.structured_stats_json != '{}' THEN excluded.structured_stats_json
                    ELSE cartobot_items.structured_stats_json
                END,
                snapshot_id = excluded.snapshot_id,
                updated_at = excluded.updated_at
            """,
            (
                str(item_key),
                str(item_name).strip(),
                how_obtained,
                mob_source,
                area_name,
                int(room_vnum) if room_vnum is not None else None,
                room_title,
                price_text,
                int(price_copper) if price_copper is not None else None,
                int(loot_count) if loot_count is not None else None,
                identified_text,
                json.dumps(structured_stats or {}, sort_keys=True),
                snapshot_id,
                now,
            ),
        )
        if commit:
            self.conn.commit()

    def upsert_cartobot_passage(
        self,
        *,
        passage_key: str,
        destination: str,
        price_text: Optional[str] = None,
        npc_name: Optional[str] = None,
        from_vnum: Optional[int] = None,
        taken_flag: bool = False,
        snapshot_id: Optional[str] = None,
        commit: bool = False,
    ) -> None:
        now = utc_now_iso()
        self.conn.execute(
            """
            INSERT INTO cartobot_passages (
                passage_key, destination, price_text, npc_name, from_vnum,
                taken_flag, snapshot_id, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(passage_key) DO UPDATE SET
                price_text = COALESCE(excluded.price_text, cartobot_passages.price_text),
                npc_name = COALESCE(excluded.npc_name, cartobot_passages.npc_name),
                from_vnum = COALESCE(excluded.from_vnum, cartobot_passages.from_vnum),
                taken_flag = MAX(cartobot_passages.taken_flag, excluded.taken_flag),
                snapshot_id = excluded.snapshot_id,
                updated_at = excluded.updated_at
            """,
            (
                str(passage_key),
                str(destination).strip(),
                price_text,
                npc_name,
                int(from_vnum) if from_vnum is not None else None,
                1 if taken_flag else 0,
                snapshot_id,
                now,
            ),
        )
        if commit:
            self.conn.commit()

    def upsert_cartobot_discrepancy(
        self,
        *,
        discrepancy_id: str,
        category: str,
        vnum: Optional[int] = None,
        room_key: Optional[str] = None,
        direction: Optional[str] = None,
        local_value: Optional[str] = None,
        cartobot_value: Optional[str] = None,
        resolution_status: str = "open",
        evidence_raw: Optional[str] = None,
        commit: bool = False,
    ) -> None:
        now = utc_now_iso()
        resolved_ts = now if resolution_status in ("verified_local", "verified_cartobot", "confirmed_conflict", "resolved") else None
        self.conn.execute(
            """
            INSERT INTO cartobot_discrepancies (
                discrepancy_id, category, vnum, room_key, direction,
                local_value, cartobot_value, resolution_status, evidence_raw,
                detected_at_utc, resolved_at_utc
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(discrepancy_id) DO UPDATE SET
                local_value = COALESCE(excluded.local_value, cartobot_discrepancies.local_value),
                cartobot_value = COALESCE(excluded.cartobot_value, cartobot_discrepancies.cartobot_value),
                resolution_status = CASE
                    WHEN cartobot_discrepancies.resolution_status IN ('verified_local', 'verified_cartobot', 'confirmed_conflict', 'resolved')
                         AND excluded.resolution_status = 'open'
                    THEN cartobot_discrepancies.resolution_status
                    ELSE excluded.resolution_status
                END,
                evidence_raw = COALESCE(excluded.evidence_raw, cartobot_discrepancies.evidence_raw),
                resolved_at_utc = COALESCE(cartobot_discrepancies.resolved_at_utc, excluded.resolved_at_utc)
            """,
            (
                str(discrepancy_id),
                str(category),
                int(vnum) if vnum is not None else None,
                room_key,
                direction,
                local_value,
                cartobot_value,
                str(resolution_status or "open"),
                evidence_raw,
                now,
                resolved_ts,
            ),
        )
        if commit:
            self.conn.commit()

    def resolve_cartobot_discrepancy(
        self,
        discrepancy_id: str,
        *,
        resolution_status: str,
        evidence_raw: Optional[str] = None,
    ) -> None:
        now = utc_now_iso()
        self.conn.execute(
            """
            UPDATE cartobot_discrepancies
            SET resolution_status = ?,
                evidence_raw = COALESCE(?, evidence_raw),
                resolved_at_utc = ?
            WHERE discrepancy_id = ?
            """,
            (str(resolution_status), evidence_raw, now, str(discrepancy_id)),
        )
        self.conn.commit()

    def list_cartobot_discrepancies(
        self,
        *,
        status: Optional[str] = None,
        category: Optional[str] = None,
        vnum: Optional[int] = None,
        limit: int = 500,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if status:
            clauses.append("resolution_status = ?")
            params.append(status)
        if category:
            clauses.append("category = ?")
            params.append(category)
        if vnum is not None:
            clauses.append("vnum = ?")
            params.append(int(vnum))
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(max(1, int(limit)))
        rows = self.conn.execute(
            f"SELECT * FROM cartobot_discrepancies {where} ORDER BY detected_at_utc DESC LIMIT ?",
            tuple(params),
        ).fetchall()
        return [dict(r) for r in rows]

    def list_cartobot_areas(self) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM cartobot_areas ORDER BY room_count DESC, area ASC"
        ).fetchall()
        return [dict(r) for r in rows]

    def list_cartobot_rooms(self, *, area: Optional[str] = None) -> list[dict[str, Any]]:
        if area:
            rows = self.conn.execute(
                "SELECT * FROM cartobot_rooms WHERE LOWER(area) = LOWER(?) ORDER BY vnum ASC",
                (area.strip(),),
            ).fetchall()
        else:
            rows = self.conn.execute("SELECT * FROM cartobot_rooms ORDER BY vnum ASC").fetchall()
        return [dict(r) for r in rows]

    def list_cartobot_exits(self, *, from_vnum: Optional[int] = None) -> list[dict[str, Any]]:
        if from_vnum is not None:
            rows = self.conn.execute(
                "SELECT * FROM cartobot_exits WHERE from_vnum = ? ORDER BY direction ASC",
                (int(from_vnum),),
            ).fetchall()
        else:
            rows = self.conn.execute(
                "SELECT * FROM cartobot_exits ORDER BY from_vnum ASC, direction ASC"
            ).fetchall()
        return [dict(r) for r in rows]

    def list_cartobot_mobs(self) -> list[dict[str, Any]]:
        rows = self.conn.execute("SELECT * FROM cartobot_mobs ORDER BY mob_key ASC").fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            d["guessed_areas"] = self._decode_json_field(d.get("guessed_areas_json"), [])
            out.append(d)
        return out

    def list_cartobot_items(self, *, area_name: Optional[str] = None) -> list[dict[str, Any]]:
        if area_name:
            rows = self.conn.execute(
                "SELECT * FROM cartobot_items WHERE LOWER(COALESCE(area_name, '')) = LOWER(?) ORDER BY item_name ASC",
                (area_name.strip(),),
            ).fetchall()
        else:
            rows = self.conn.execute("SELECT * FROM cartobot_items ORDER BY item_name ASC").fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            d["structured_stats"] = self._decode_json_field(d.get("structured_stats_json"), {})
            out.append(d)
        return out

    def list_cartobot_passages(self) -> list[dict[str, Any]]:
        rows = self.conn.execute("SELECT * FROM cartobot_passages ORDER BY destination ASC").fetchall()
        return [dict(r) for r in rows]

    def get_cartobot_world_summary(self) -> dict[str, Any]:
        counts: dict[str, int] = {}
        for tbl in (
            "cartobot_areas",
            "cartobot_rooms",
            "cartobot_exits",
            "cartobot_mobs",
            "cartobot_items",
            "cartobot_passages",
            "cartobot_discrepancies",
            "rooms",
            "room_exits",
            "areas",
        ):
            r = self.conn.execute(f"SELECT COUNT(*) AS c FROM {tbl}").fetchone()
            counts[tbl] = int(r["c"]) if r else 0

        disc_rows = self.conn.execute(
            """
            SELECT category, resolution_status, COUNT(*) AS c
            FROM cartobot_discrepancies
            GROUP BY category, resolution_status
            """
        ).fetchall()
        by_category: dict[str, dict[str, int]] = {}
        for dr in disc_rows:
            by_category.setdefault(str(dr["category"]), {})[str(dr["resolution_status"])] = int(dr["c"])

        exit_states = self.conn.execute(
            """
            SELECT conflict_status, local_verified, COUNT(*) AS c
            FROM cartobot_exits
            GROUP BY conflict_status, local_verified
            """
        ).fetchall()
        return {
            "counts": counts,
            "discrepancies_by_category": by_category,
            "cartobot_exits_breakdown": [dict(r) for r in exit_states],
            "latest_snapshot": self.get_latest_cartobot_snapshot(),
        }







