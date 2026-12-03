"""Phase 3A: Provenance-aware knowledge claim extraction and player-supplied knowledge API.

Python 3.10+ stdlib only.
This module does NOT alter combat, survival, shopping, quest, or autonomous gameplay decisions.
All help-extracted and player-supplied claims begin unverified (or ambiguous) and retain
full provenance links back to source documents, speakers, timestamps, and evidence records.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from typing import Any, Callable, Optional

from dod_bot_pkg.config import KNOWN_CLASSES, KNOWN_RACES
from dod_bot_pkg.db import BotDatabase
from dod_bot_pkg.parser import strip_ansi

HELP_EXTRACTOR_PARSER_VERSION = "phase3a_help_v1"
PLAYER_CLAIM_PARSER_VERSION = "phase3a_player_v1"
PLAYER_KNOWLEDGE_SEED_VERSION = "phase3b_player_seed_v1"

ALLOWED_SOURCE_TYPES = frozenset({"help", "player", "empirical", "experimental"})
ALLOWED_VERIFICATION_STATUSES = frozenset(
    {
        "unverified",
        "ambiguous",
        "partially_supported",
        "corroborated",
        "refuted",
        "superseded",
    }
)

SINGLE_VALUE_CONFLICT_PREDICATES = frozenset(
    {
        "min_level",
        "level_range",
        "resource_cost",
        "duration",
        "cooldown",
        "syntax",
        "class_restriction",
        "race_restriction",
        "alignment_restriction",
        "location",
        "boolean_rule",
    }
)

_HELP_REFUSAL_SUBSTRINGS: tuple[str, ...] = (
    "no help on",
    "no help found",
    "no such help",
    "sorry, no help",
    "immortal only",
    "for immortals only",
    "that is an immortal",
    "you cannot view",
    "you can't view",
    "you aren't high enough level",
    "you are not high enough level",
    "permission denied",
    "huh?",
)

_PURE_BORDER_RE = re.compile(r"^\s*[+|*#=\-~_│║┌┐└┘├┤┬┴┼\[\]\s]{2,}\s*$")
_LABEL_LINE_RE = re.compile(r"^\s*([A-Za-z][A-Za-z0-9 /'_-]{1,35}?)\s*:\s*(.+?)\s*$")
_LEADING_ARTICLE_RE = re.compile(r"^(?:a|an|the|some)\s+", re.IGNORECASE)

_AMBIGUITY_MARKERS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("modal_hedging", re.compile(r"\b(?:may|might|could|possibly|perhaps|seem|seems|appear|appears)\b", re.IGNORECASE)),
    ("frequency_hedging", re.compile(r"\b(?:sometimes|occasionally|often|usually|rarely|seldom|chance|randomly|random)\b", re.IGNORECASE)),
    ("uncertainty_phrase", re.compile(r"\b(?:varies|variable|unknown|unclear|unconfirmed|uncertain|believes?|estimate[ds]?|estimated|depends(?:\s+on)?|rumor(?:ed)?|rumour(?:ed)?|legend\s+says|some\s+say|allegedly|supposedly|unidentified|not\s+(?:an\s+)?established|requiring\s+further|requires?\s+further)\b", re.IGNORECASE)),
    ("approximate_quantity", re.compile(r"\b(?:approximately|approx\.?|roughly|around|about\s+\d+|\d+\s+or\s+so)\b", re.IGNORECASE)),
    ("unquantified_magnitude", re.compile(r"\b(?:a\s+lot\s+of|lots\s+of|heavy|significant|moderate|slight|some|little|much|high|low)\s+(?:mana|hp|health|bp|blood|move|movement|mv|damage|xp|gold|delay|cooldown)\b", re.IGNORECASE)),
    ("question_uncertainty", re.compile(r"\?\s*$")),
)

_MECHANICAL_CUE_RE = re.compile(
    r"\b(?:level|lvl|mana|bp|blood\s*points?|hp|hit\s*points?|hitpoints?|mv|move(?:ment)?|"
    r"damage|heal|cure|restore|drain|cost|costs|cooldown|delay|wait|duration|tick|ticks|"
    r"round|rounds|minute|minutes|second|seconds|hour|hours|align(?:ment)?|corpse|death|"
    r"die|fatal|recall|flee|wimpy|quest|qp|xp|exp|experience|gold|copper|coin|coins|"
    r"save|saves|resist|resistant|immune|immunity|vulnerable|vulnerability|armor|ac|"
    r"hitroll|damroll|str|int|wis|dex|con|cha|luck|practice|train|adept|affect|affects|"
    r"buff|debuff|poison|curse|blind|sleep|stun|bash|trip|backstab|parry|dodge|block|"
    r"combat|aggressive|aggro|require|requires|prerequisite|restrict|restricted|cannot|"
    r"can't|only|forbid|forbidden|unlock|lock|key|door|portal|cast|skill|spell)\b",
    re.IGNORECASE,
)

_ALIGNMENT_WORDS: tuple[str, ...] = (
    "angelic",
    "saintly",
    "good",
    "neutral",
    "wicked",
    "evil",
    "demonic",
    "satanic",
)

_NEGATION_RE = re.compile(
    r"\b(?:not|cannot|can't|couldn't|never|no|none|neither|nor|forbid|forbidden|"
    r"prohibit|prohibited|prevent|prevents|fails\s+to|unable\s+to|doesn't|don't|does\s+not|do\s+not|won't|will\s+not)\b",
    re.IGNORECASE,
)

_CONTENT_STOPWORDS = frozenset(
    {
        "a", "an", "the", "and", "or", "but", "if", "then", "else", "when", "while",
        "in", "on", "at", "by", "for", "from", "of", "to", "with", "into", "onto",
        "is", "are", "was", "were", "be", "been", "being", "it", "its", "this", "that",
        "these", "those", "you", "your", "they", "their", "them", "can", "could",
        "may", "might", "will", "would", "shall", "should", "do", "does", "did",
        "not", "cannot", "never", "no", "only", "always", "usually", "sometimes",
    }
)


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def normalize_subject(subject: str) -> str:
    plain = strip_ansi(str(subject or "")).strip()
    plain = plain.strip(" .!?,;:\"'")
    while True:
        stripped = _LEADING_ARTICLE_RE.sub("", plain).strip()
        if stripped == plain:
            break
        plain = stripped
    plain = re.sub(r"\s+", " ", plain.lower()).strip()
    return plain or "unknown"


def is_help_refusal_or_missing(plain_block: str) -> bool:
    low = strip_ansi(plain_block or "").strip().lower()
    if not low:
        return True
    return any(tok in low for tok in _HELP_REFUSAL_SUBSTRINGS)


def detect_ambiguity(text: str) -> tuple[bool, Optional[str]]:
    plain = strip_ansi(text or "").strip()
    if not plain:
        return True, "empty_text"
    reasons: list[str] = []
    for label, pat in _AMBIGUITY_MARKERS:
        m = pat.search(plain)
        if m:
            reasons.append(f"{label}:{m.group(0).strip().lower()}")
    if reasons:
        return True, "; ".join(reasons)
    return False, None


def _match_known_classes(text: str) -> list[str]:
    low = text.lower()
    found: list[str] = []
    for cls_name in KNOWN_CLASSES:
        c_low = cls_name.lower()
        if re.search(rf"\b{re.escape(c_low)}s?\b", low):
            if c_low not in found:
                found.append(c_low)
    return sorted(found)


def _match_known_races(text: str) -> list[str]:
    low = text.lower()
    found: list[str] = []
    for race_name in KNOWN_RACES:
        r_low = race_name.lower()
        if re.search(rf"\b{re.escape(r_low)}(?:s|es)?\b", low):
            if r_low not in found:
                found.append(r_low)
    return sorted(found)


def _match_alignments(text: str) -> list[str]:
    low = text.lower()
    found: list[str] = []
    for word in _ALIGNMENT_WORDS:
        if re.search(rf"\b{re.escape(word)}\b", low):
            if word not in found:
                found.append(word)
    return sorted(found)


def extract_explicit_conditions(text: str) -> dict[str, Any]:
    """Extract only explicitly stated class/race/alignment/level/context conditions."""
    plain = strip_ansi(text or "").strip()
    low = plain.lower()
    cond: dict[str, Any] = {}

    classes = _match_known_classes(plain)
    if classes:
        cond["classes"] = classes
    races = _match_known_races(plain)
    if races:
        cond["races"] = races
    alignments = _match_alignments(plain)
    if alignments:
        cond["alignments"] = alignments

    m_lvl_range = re.search(r"\blevels?\s*(\d+)\s*(?:-|to)\s*(\d+)\b", low)
    if m_lvl_range:
        lo, hi = int(m_lvl_range.group(1)), int(m_lvl_range.group(2))
        cond["min_level"] = min(lo, hi)
        cond["max_level"] = max(lo, hi)
    else:
        m_min_lvl = re.search(
            r"(?:at\s+least\s+level|min(?:imum)?\s+level|level)\s*[:=]?\s*(\d+)\+?",
            low,
        )
        if m_min_lvl:
            cond["min_level"] = int(m_min_lvl.group(1))

    contexts: list[str] = []
    for ctx_name, ctx_pat in (
        ("in_combat", r"\b(?:in\s+combat|during\s+combat|while\s+fighting)\b"),
        ("out_of_combat", r"\b(?:out\s+of\s+combat|not\s+in\s+combat|ooc)\b"),
        ("standing", r"\b(?:must\s+be\s+standing|while\s+standing)\b"),
        ("resting", r"\b(?:while\s+resting|when\s+resting)\b"),
        ("sleeping", r"\b(?:while\s+sleeping|when\s+sleeping)\b"),
        ("indoors", r"\bindoors?\b"),
        ("outdoors", r"\boutdoors?\b"),
        ("night", r"\b(?:at\s+night|nighttime|during\s+the\s+night)\b"),
        ("day", r"\b(?:during\s+the\s+day|daytime|in\s+sunlight|sunlight)\b"),
    ):
        if re.search(ctx_pat, low):
            contexts.append(ctx_name)
    if contexts:
        cond["contexts"] = sorted(contexts)

    return cond


def normalize_conditions(
    conditions: Optional[dict[str, Any]],
) -> tuple[dict[str, Any], dict[str, Optional[Any]]]:
    """Normalize conditions dict and derive scalar filter fields without inventing data."""
    if not conditions:
        return {}, {
            "applicable_class": None,
            "applicable_race": None,
            "applicable_alignment": None,
            "applicable_min_level": None,
            "applicable_max_level": None,
            "applicable_context": None,
        }

    norm: dict[str, Any] = {}
    classes: list[str] = []
    if conditions.get("class_name"):
        classes.append(str(conditions["class_name"]).strip().lower())
    if conditions.get("class"):
        classes.append(str(conditions["class"]).strip().lower())
    for item in conditions.get("classes") or []:
        s = str(item).strip().lower()
        if s and s not in classes:
            classes.append(s)
    classes = sorted({c for c in classes if c})
    if classes:
        norm["classes"] = classes

    races: list[str] = []
    if conditions.get("race"):
        races.append(str(conditions["race"]).strip().lower())
    for item in conditions.get("races") or []:
        s = str(item).strip().lower()
        if s and s not in races:
            races.append(s)
    races = sorted({r for r in races if r})
    if races:
        norm["races"] = races

    alignments: list[str] = []
    if conditions.get("alignment"):
        alignments.append(str(conditions["alignment"]).strip().lower())
    for item in conditions.get("alignments") or []:
        s = str(item).strip().lower()
        if s and s not in alignments:
            alignments.append(s)
    alignments = sorted({a for a in alignments if a})
    if alignments:
        norm["alignments"] = alignments

    min_lvl: Optional[int] = None
    max_lvl: Optional[int] = None
    for k in ("min_level", "level"):
        if conditions.get(k) is not None and not isinstance(conditions.get(k), bool):
            try:
                min_lvl = int(conditions[k])
                break
            except (TypeError, ValueError):
                pass
    if conditions.get("max_level") is not None and not isinstance(conditions.get("max_level"), bool):
        try:
            max_lvl = int(conditions["max_level"])
        except (TypeError, ValueError):
            pass
    if min_lvl is not None:
        norm["min_level"] = min_lvl
    if max_lvl is not None:
        norm["max_level"] = max_lvl

    contexts: list[str] = []
    if conditions.get("context"):
        contexts.append(str(conditions["context"]).strip().lower())
    for item in conditions.get("contexts") or []:
        s = str(item).strip().lower()
        if s and s not in contexts:
            contexts.append(s)
    contexts = sorted({c for c in contexts if c})
    if contexts:
        norm["contexts"] = contexts

    for k, v in conditions.items():
        if k in ("class_name", "class", "classes", "race", "races", "alignment", "alignments", "min_level", "max_level", "level", "context", "contexts"):
            continue
        if v is not None and v != "" and v != [] and v != {}:
            norm[k] = v

    scalar = {
        "applicable_class": ", ".join(classes) if classes else None,
        "applicable_race": ", ".join(races) if races else None,
        "applicable_alignment": ", ".join(alignments) if alignments else None,
        "applicable_min_level": min_lvl,
        "applicable_max_level": max_lvl,
        "applicable_context": ", ".join(contexts) if contexts else None,
    }
    return norm, scalar


def parse_explicit_costs(text: str) -> tuple[dict[str, Any], bool]:
    """Parse explicit resource costs without inventing missing numbers."""
    plain = strip_ansi(text or "").strip()
    low = plain.lower()
    costs: dict[str, Any] = {}
    ambiguous = False

    if re.search(r"\b(?:no\s+cost|free|0\s+(?:mana|bp|blood|mv|move)|costs?\s+nothing)\b", low):
        costs["free"] = True
        return costs, False

    unit_map = {
        "mana": "mana",
        "m": "mana",
        "bp": "bp",
        "blood": "bp",
        "blood point": "bp",
        "blood points": "bp",
        "hp": "hp",
        "hit points": "hp",
        "hitpoint": "hp",
        "hitpoints": "hp",
        "mv": "mv",
        "move": "mv",
        "movement": "mv",
        "moves": "mv",
        "gold": "gold",
        "gp": "gold",
        "copper": "copper",
        "cp": "copper",
        "coin": "copper",
        "coins": "copper",
    }
    for m in re.finditer(
        r"\b(\d+)\s*(mana|bp|blood\s+points?|blood|hp|hit\s*points?|mv|moves?|movement|gold|gp|copper|cp|coins?)\b",
        low,
    ):
        val = int(m.group(1))
        raw_u = re.sub(r"\s+", " ", m.group(2).strip())
        canon = unit_map.get(raw_u, raw_u)
        costs[canon] = val

    if not costs:
        m_qual = re.search(
            r"\b(mana|bp|blood\s+points?|blood|hp|mv|move(?:ment)?|gold|copper|coins?)\b",
            low,
        )
        if m_qual:
            raw_u = re.sub(r"\s+", " ", m_qual.group(1).strip())
            canon = unit_map.get(raw_u, raw_u)
            costs[f"{canon}_unknown_amount"] = plain
            ambiguous = True

    is_amb, _ = detect_ambiguity(plain)
    return costs, (ambiguous or is_amb)


def _normalize_assertion_text(text: str) -> str:
    plain = strip_ansi(text or "").strip().lower()
    plain = re.sub(r"\s+", " ", plain)
    plain = plain.strip(" .!?;:")
    return plain


def build_claim_identity(
    *,
    domain: str,
    subject: str,
    predicate: str,
    claim_summary: str,
    conditions: Optional[dict[str, Any]] = None,
    prerequisites: Optional[list[Any]] = None,
    costs: Optional[dict[str, Any]] = None,
    effects: Optional[dict[str, Any]] = None,
    restrictions: Optional[dict[str, Any]] = None,
    applicable_min_level: Optional[int] = None,
    applicable_max_level: Optional[int] = None,
) -> tuple[str, str, str]:
    """Compute canonical (claim_key, conflict_slot_key, assertion_sig)."""
    norm_domain = (domain or "general").strip().lower()
    norm_subj = normalize_subject(subject)
    norm_pred = (predicate or "mechanic_assertion").strip().lower()
    norm_cond, scalar = normalize_conditions(conditions)
    cond_sig = json.dumps(norm_cond, sort_keys=True)
    conflict_slot_key = sha256_text(f"{norm_domain}|{norm_subj}|{norm_pred}|{cond_sig}")

    eff_min = applicable_min_level if applicable_min_level is not None else scalar["applicable_min_level"]
    eff_max = applicable_max_level if applicable_max_level is not None else scalar["applicable_max_level"]

    if norm_pred == "min_level" and eff_min is not None:
        sig_payload: Any = {"min_level": int(eff_min), "max_level": int(eff_max) if eff_max is not None else None}
    elif norm_pred == "level_range" and (eff_min is not None or eff_max is not None):
        sig_payload = {"min_level": eff_min, "max_level": eff_max}
    elif norm_pred == "resource_cost" and costs:
        sig_payload = {"costs": costs}
    elif norm_pred == "syntax" and effects and effects.get("syntax"):
        sig_payload = {"syntax": _normalize_assertion_text(str(effects["syntax"]))}
    elif norm_pred == "duration" and effects and ("duration_sec" in effects or "duration_text" in effects):
        sig_payload = {
            "duration_sec": effects.get("duration_sec"),
            "duration_text": _normalize_assertion_text(str(effects.get("duration_text") or "")),
        }
    elif norm_pred == "cooldown" and (
        (restrictions and ("cooldown_sec" in restrictions or "cooldown_text" in restrictions))
        or (effects and ("cooldown_sec" in effects or "cooldown_text" in effects))
    ):
        src_obj = restrictions if (restrictions and ("cooldown_sec" in restrictions or "cooldown_text" in restrictions)) else effects or {}
        sig_payload = {
            "cooldown_sec": src_obj.get("cooldown_sec"),
            "cooldown_text": _normalize_assertion_text(str(src_obj.get("cooldown_text") or "")),
        }
    elif norm_pred in ("class_restriction", "race_restriction", "alignment_restriction") and restrictions:
        sig_payload = {"restrictions": restrictions}
    elif norm_pred == "location" and effects and effects.get("location"):
        sig_payload = {"location": _normalize_assertion_text(str(effects["location"]))}
    else:
        sig_payload = {
            "summary": _normalize_assertion_text(claim_summary),
            "prerequisites": prerequisites or [],
            "costs": costs or {},
            "effects": effects or {},
            "restrictions": restrictions or {},
            "min_level": eff_min,
            "max_level": eff_max,
        }

    assertion_sig = sha256_text(json.dumps(sig_payload, sort_keys=True))
    claim_key = sha256_text(f"{conflict_slot_key}|{assertion_sig}")
    return claim_key, conflict_slot_key, assertion_sig


def _extract_numeric_unit_pairs(text: str) -> dict[str, set[float]]:
    plain = strip_ansi(text or "").lower()
    pairs: dict[str, set[float]] = {}
    for m in re.finditer(
        r"\b(\d+(?:\.\d+)?)\s*(mana|bp|blood\s*points?|hp|mv|move|gold|gp|copper|cp|minutes?|mins?|seconds?|secs?|hours?|hrs?|ticks?|rounds?|pulses?|levels?|lvl)\b",
        plain,
    ):
        val = float(m.group(1))
        raw_u = re.sub(r"\s+", " ", m.group(2).strip())
        canon_map = {
            "m": "mana",
            "blood": "bp",
            "blood point": "bp",
            "blood points": "bp",
            "gp": "gold",
            "cp": "copper",
            "min": "minute",
            "mins": "minute",
            "minute": "minute",
            "minutes": "minute",
            "sec": "second",
            "secs": "second",
            "second": "second",
            "seconds": "second",
            "hr": "hour",
            "hrs": "hour",
            "hour": "hour",
            "hours": "hour",
            "tick": "tick",
            "ticks": "tick",
            "round": "round",
            "rounds": "round",
            "pulse": "pulse",
            "pulses": "pulse",
            "lvl": "level",
            "level": "level",
            "levels": "level",
        }
        unit = canon_map.get(raw_u, raw_u)
        pairs.setdefault(unit, set()).add(val)
    return pairs


def _content_tokens(text: str) -> set[str]:
    cleaned = re.sub(r"[^a-z0-9\s-]", " ", strip_ansi(text or "").lower())
    return {
        tok.strip("-")
        for tok in cleaned.split()
        if tok.strip("-") and len(tok.strip("-")) >= 3 and tok.strip("-") not in _CONTENT_STOPWORDS
    }


def detect_claim_conflict(
    candidate: dict[str, Any],
    existing: dict[str, Any],
) -> Optional[str]:
    """Conservatively determine whether two claims on the same conflict slot contradict each other."""
    if str(candidate.get("claim_key") or "") == str(existing.get("claim_key") or ""):
        return None
    if str(candidate.get("conflict_slot_key") or "") != str(existing.get("conflict_slot_key") or ""):
        return None
    if str(candidate.get("assertion_sig") or "") == str(existing.get("assertion_sig") or ""):
        return None

    pred = str(candidate.get("predicate") or "").strip().lower()

    if pred in ("min_level", "level_range"):
        c_min = candidate.get("applicable_min_level")
        e_min = existing.get("applicable_min_level")
        c_max = candidate.get("applicable_max_level")
        e_max = existing.get("applicable_max_level")
        if c_min is not None and e_min is not None and int(c_min) != int(e_min):
            return f"min_level_mismatch ({c_min} vs {e_min})"
        if c_max is not None and e_max is not None and int(c_max) != int(e_max):
            return f"max_level_mismatch ({c_max} vs {e_max})"
        return None

    if pred == "resource_cost":
        c_costs = candidate.get("costs") or {}
        e_costs = existing.get("costs") or {}
        if bool(c_costs.get("free")) != bool(e_costs.get("free")):
            if c_costs and e_costs:
                return "cost_free_vs_nonzero"
        for unit in ("mana", "bp", "hp", "mv", "gold", "copper"):
            if unit in c_costs and unit in e_costs:
                if c_costs[unit] is not None and e_costs[unit] is not None:
                    if float(c_costs[unit]) != float(e_costs[unit]):
                        return f"cost_{unit}_mismatch ({c_costs[unit]} vs {e_costs[unit]})"
        return None

    if pred == "duration":
        c_eff = candidate.get("effects") or {}
        e_eff = existing.get("effects") or {}
        c_sec = c_eff.get("duration_sec")
        e_sec = e_eff.get("duration_sec")
        if c_sec is not None and e_sec is not None and float(c_sec) != float(e_sec):
            return f"duration_mismatch ({c_sec}s vs {e_sec}s)"
        c_txt = _normalize_assertion_text(str(c_eff.get("duration_text") or ""))
        e_txt = _normalize_assertion_text(str(e_eff.get("duration_text") or ""))
        if c_txt and e_txt and c_txt != e_txt and not candidate.get("is_ambiguous") and not existing.get("is_ambiguous"):
            return f"duration_text_mismatch ({c_txt} vs {e_txt})"
        return None

    if pred == "cooldown":
        c_r = candidate.get("restrictions") or {}
        e_r = existing.get("restrictions") or {}
        c_sec = c_r.get("cooldown_sec")
        e_sec = e_r.get("cooldown_sec")
        if c_sec is not None and e_sec is not None and float(c_sec) != float(e_sec):
            return f"cooldown_mismatch ({c_sec}s vs {e_sec}s)"
        return None

    if pred in ("class_restriction", "race_restriction", "alignment_restriction"):
        c_r = candidate.get("restrictions") or {}
        e_r = existing.get("restrictions") or {}
        for key in ("allowed_classes", "allowed_races", "allowed_alignments"):
            forb_key = key.replace("allowed_", "forbidden_")
            c_allow = {str(x).lower() for x in (c_r.get(key) or [])}
            e_allow = {str(x).lower() for x in (e_r.get(key) or [])}
            c_forb = {str(x).lower() for x in (c_r.get(forb_key) or [])}
            e_forb = {str(x).lower() for x in (e_r.get(forb_key) or [])}
            if (c_allow & e_forb) or (e_allow & c_forb):
                return f"{pred}_allow_vs_forbid"
            if c_allow and e_allow and c_allow != e_allow:
                return f"{pred}_allowed_set_mismatch"
        if c_r.get("alignment_range") and e_r.get("alignment_range"):
            if c_r["alignment_range"] != e_r["alignment_range"]:
                return "alignment_range_mismatch"
        return None

    if pred in ("syntax", "location"):
        c_val = _normalize_assertion_text(
            str((candidate.get("effects") or {}).get(pred) or candidate.get("claim_summary") or "")
        )
        e_val = _normalize_assertion_text(
            str((existing.get("effects") or {}).get(pred) or existing.get("claim_summary") or "")
        )
        if c_val and e_val and c_val != e_val:
            return f"{pred}_mismatch"
        return None

    # General / effect / mechanic_assertion / player_tip: conservative contradiction checks
    c_text = str(candidate.get("source_text") or candidate.get("claim_summary") or "")
    e_text = str(existing.get("source_text") or existing.get("claim_summary") or "")

    # 1. Numeric mismatch on the same explicit unit
    c_nums = _extract_numeric_unit_pairs(c_text)
    e_nums = _extract_numeric_unit_pairs(e_text)
    for unit in set(c_nums) & set(e_nums):
        if c_nums[unit] != e_nums[unit]:
            return f"numeric_{unit}_mismatch ({sorted(c_nums[unit])} vs {sorted(e_nums[unit])})"

    # 2. Structured location mismatch inside effects
    c_loc = _normalize_assertion_text(str((candidate.get("effects") or {}).get("location") or ""))
    e_loc = _normalize_assertion_text(str((existing.get("effects") or {}).get("location") or ""))
    if c_loc and e_loc and c_loc != e_loc:
        return f"location_mismatch ({c_loc} vs {e_loc})"

    # 3. Opposing negation polarity on substantial token overlap
    c_neg = bool(_NEGATION_RE.search(c_text))
    e_neg = bool(_NEGATION_RE.search(e_text))
    if c_neg != e_neg:
        c_toks = _content_tokens(c_text)
        e_toks = _content_tokens(e_text)
        overlap = c_toks & e_toks
        denom = max(1, min(len(c_toks), len(e_toks)))
        if len(overlap) >= 2 and (len(overlap) / float(denom)) >= 0.45:
            return "polarity_contradiction"

    return None


def _infer_help_domain(primary_keyword: str, body_plain: str) -> str:
    kw_low = primary_keyword.strip().lower()
    body_low = body_plain.lower()
    if any(k == kw_low for k in KNOWN_CLASSES):
        return "class"
    if any(k == kw_low for k in KNOWN_RACES):
        return "race"
    if "alignment" in kw_low or ("alignment" in body_low and "range" in body_low and "-1000" in body_low):
        return "alignment"
    if any(tok in kw_low for tok in ("death", "corpse", "die", "resurrect")):
        return "death_corpse"
    if any(tok in kw_low for tok in ("quest", "riddle")):
        return "quest"
    if "spell" in body_low or re.search(r"\bcast\s+'?" + re.escape(kw_low), body_low) or "mana" in body_low:
        return "spell"
    if "skill" in body_low or "practice" in body_low:
        return "skill"
    if "syntax:" in body_low or "usage:" in body_low:
        return "command"
    if any(tok in body_low for tok in ("level", "damage", "combat", "armor", "ac")):
        return "combat_mechanic"
    return "general"


def _parse_duration_or_cooldown_seconds(val_text: str) -> tuple[Optional[float], bool]:
    low = val_text.lower()
    m = re.search(r"(\d+(?:\.\d+)?)\s*(seconds?|secs?|minutes?|mins?|hours?|hrs?|ticks?|rounds?|pulses?)", low)
    if not m:
        return None, True
    num = float(m.group(1))
    unit = m.group(2)
    if unit.startswith("sec"):
        return num, False
    if unit.startswith("min"):
        return num * 60.0, False
    if unit.startswith("h"):
        return num * 3600.0, False
    # MUD ticks/rounds/pulses do not have a universally constant real-second conversion; keep text & mark None seconds
    return None, False


def _split_prose_segments(lines: list[str]) -> list[str]:
    """Join wrapped prose lines into sentence-like segments conservatively."""
    blocks: list[str] = []
    cur: list[str] = []
    for raw in lines:
        s = raw.strip()
        if not s or _PURE_BORDER_RE.match(s):
            if cur:
                blocks.append(" ".join(cur))
                cur = []
            continue
        cur.append(s)
    if cur:
        blocks.append(" ".join(cur))

    segments: list[str] = []
    for blk in blocks:
        parts = re.split(r"(?<=[.!?])\s+(?=[A-Z0-9'\"(])", blk)
        for p in parts:
            clean = re.sub(r"\s+", " ", p).strip()
            if clean:
                segments.append(clean)
    return segments


def _make_claim_dict(
    *,
    domain: str,
    subject: str,
    predicate: str,
    claim_summary: str,
    source_type: str,
    source_table: Optional[str],
    source_topic: Optional[str],
    source_entity: Optional[str],
    source_text: str,
    source_doc_hash: Optional[str],
    parser_version: str,
    conditions: Optional[dict[str, Any]] = None,
    prerequisites: Optional[list[Any]] = None,
    costs: Optional[dict[str, Any]] = None,
    effects: Optional[dict[str, Any]] = None,
    restrictions: Optional[dict[str, Any]] = None,
    applicable_min_level: Optional[int] = None,
    applicable_max_level: Optional[int] = None,
    is_ambiguous: bool = False,
    ambiguity_reason: Optional[str] = None,
    metadata: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    norm_cond, scalar = normalize_conditions(conditions)
    eff_min = applicable_min_level if applicable_min_level is not None else scalar["applicable_min_level"]
    eff_max = applicable_max_level if applicable_max_level is not None else scalar["applicable_max_level"]
    if eff_min is not None:
        norm_cond.setdefault("min_level", int(eff_min))
    if eff_max is not None:
        norm_cond.setdefault("max_level", int(eff_max))

    claim_key, conflict_slot_key, assertion_sig = build_claim_identity(
        domain=domain,
        subject=subject,
        predicate=predicate,
        claim_summary=claim_summary,
        conditions=norm_cond,
        prerequisites=prerequisites,
        costs=costs,
        effects=effects,
        restrictions=restrictions,
        applicable_min_level=eff_min,
        applicable_max_level=eff_max,
    )
    return {
        "claim_key": claim_key,
        "conflict_slot_key": conflict_slot_key,
        "assertion_sig": assertion_sig,
        "domain": domain,
        "subject": subject,
        "norm_subject": normalize_subject(subject),
        "predicate": predicate,
        "claim_summary": claim_summary,
        "source_type": source_type,
        "source_table": source_table,
        "source_topic": source_topic,
        "source_entity": source_entity,
        "source_text": source_text,
        "source_text_hash": sha256_text(source_text),
        "source_doc_hash": source_doc_hash,
        "parser_version": parser_version,
        "applicable_class": scalar["applicable_class"],
        "applicable_race": scalar["applicable_race"],
        "applicable_alignment": scalar["applicable_alignment"],
        "applicable_min_level": eff_min,
        "applicable_max_level": eff_max,
        "applicable_context": scalar["applicable_context"],
        "conditions": norm_cond,
        "prerequisites": prerequisites or [],
        "costs": costs or {},
        "effects": effects or {},
        "restrictions": restrictions or {},
        "is_ambiguous": bool(is_ambiguous),
        "ambiguity_reason": ambiguity_reason,
        "metadata": metadata or {},
    }


def extract_candidates_from_help_topic(
    topic: dict[str, Any],
    *,
    parser_version: str = HELP_EXTRACTOR_PARSER_VERSION,
) -> dict[str, Any]:
    """Conservatively extract candidate claims and unparsed/ambiguous segments from a help_topics row.

    Never invents missing numbers/mechanics, never promotes extracted claims to verified,
    and retains unparsed/ambiguous segments linked to the original help topic.
    """
    primary_kw = str(topic.get("primary_keyword") or "").strip()
    body_raw = str(topic.get("body_plain") or topic.get("body_raw_ansi") or "")
    body_plain = strip_ansi(body_raw).strip()
    if not primary_kw or not body_plain:
        return {
            "primary_keyword": primary_kw,
            "source_doc_hash": sha256_text(body_plain) if body_plain else None,
            "claims": [],
            "unparsed_segments": [],
            "skipped_reason": "empty_body",
        }

    doc_hash = sha256_text(body_plain)
    subject = primary_kw.lower()
    domain = _infer_help_domain(primary_kw, body_plain)

    if is_help_refusal_or_missing(body_plain):
        return {
            "primary_keyword": primary_kw,
            "source_doc_hash": doc_hash,
            "claims": [],
            "unparsed_segments": [
                {
                    "source_table": "help_topics",
                    "source_topic": primary_kw,
                    "source_entity": subject,
                    "segment_index": 0,
                    "raw_text": body_raw,
                    "plain_text": body_plain,
                    "text_hash": doc_hash,
                    "source_doc_hash": doc_hash,
                    "reason": "help_refusal_or_missing",
                    "parser_version": parser_version,
                }
            ],
            "skipped_reason": "help_refusal_or_missing",
        }

    claims: list[dict[str, Any]] = []
    unparsed: list[dict[str, Any]] = []
    prose_lines: list[str] = []
    seen_claim_keys: set[str] = set()

    def _add_claim(c: dict[str, Any]) -> None:
        if c["claim_key"] not in seen_claim_keys:
            seen_claim_keys.add(c["claim_key"])
            claims.append(c)

    raw_lines = body_plain.splitlines()
    for idx, line in enumerate(raw_lines):
        s = line.strip()
        if not s or _PURE_BORDER_RE.match(s):
            continue
        # Ignore bare title echo line like "RECALL" or "'MAGIC MISSILE'"
        if idx <= 2 and s.strip("'\"").upper() == primary_kw.upper():
            continue

        m_lbl = _LABEL_LINE_RE.match(s)
        if m_lbl:
            label = m_lbl.group(1).strip().lower()
            val = m_lbl.group(2).strip()
            line_amb, line_amb_reason = detect_ambiguity(s)
            line_cond = extract_explicit_conditions(val)

            if label in ("see also", "related", "keywords", "topic"):
                # Cross-reference header; not a mechanical claim and not unparsed noise
                continue

            if label in ("syntax", "usage"):
                _add_claim(
                    _make_claim_dict(
                        domain=domain,
                        subject=subject,
                        predicate="syntax",
                        claim_summary=f"Syntax: {val}",
                        source_type="help",
                        source_table="help_topics",
                        source_topic=primary_kw,
                        source_entity=subject,
                        source_text=s,
                        source_doc_hash=doc_hash,
                        parser_version=parser_version,
                        effects={"syntax": val},
                        is_ambiguous=line_amb,
                        ambiguity_reason=line_amb_reason,
                    )
                )
                continue

            if label in ("level", "min level", "minimum level", "rec level", "levels"):
                m_rng = re.search(r"(\d+)\s*(?:-|to)\s*(\d+)", val)
                m_int = re.search(r"(\d+)", val)
                if m_rng:
                    lo, hi = int(m_rng.group(1)), int(m_rng.group(2))
                    _add_claim(
                        _make_claim_dict(
                            domain=domain,
                            subject=subject,
                            predicate="level_range",
                            claim_summary=f"Level range {min(lo, hi)}-{max(lo, hi)}",
                            source_type="help",
                            source_table="help_topics",
                            source_topic=primary_kw,
                            source_entity=subject,
                            source_text=s,
                            source_doc_hash=doc_hash,
                            parser_version=parser_version,
                            applicable_min_level=min(lo, hi),
                            applicable_max_level=max(lo, hi),
                            is_ambiguous=line_amb,
                            ambiguity_reason=line_amb_reason,
                        )
                    )
                elif m_int:
                    lvl = int(m_int.group(1))
                    _add_claim(
                        _make_claim_dict(
                            domain=domain,
                            subject=subject,
                            predicate="min_level",
                            claim_summary=f"Minimum level {lvl}",
                            source_type="help",
                            source_table="help_topics",
                            source_topic=primary_kw,
                            source_entity=subject,
                            source_text=s,
                            source_doc_hash=doc_hash,
                            parser_version=parser_version,
                            applicable_min_level=lvl,
                            is_ambiguous=line_amb,
                            ambiguity_reason=line_amb_reason,
                        )
                    )
                else:
                    unparsed.append(
                        {
                            "source_table": "help_topics",
                            "source_topic": primary_kw,
                            "source_entity": subject,
                            "segment_index": idx,
                            "raw_text": s,
                            "plain_text": s,
                            "text_hash": sha256_text(s),
                            "source_doc_hash": doc_hash,
                            "reason": "ambiguous_phrasing" if line_amb else "numeric_unknown",
                            "parser_version": parser_version,
                        }
                    )
                continue

            if label in ("cost", "costs", "mana", "mana cost", "bp", "blood", "move", "mv"):
                cost_input = val if any(u in val.lower() for u in ("mana", "bp", "blood", "hp", "mv", "move", "gold", "copper", "free", "nothing")) else f"{val} {label}"
                costs, cost_amb = parse_explicit_costs(cost_input)
                amb = line_amb or cost_amb
                amb_reason = line_amb_reason or ("cost_amount_unspecified" if cost_amb else None)
                if costs:
                    _add_claim(
                        _make_claim_dict(
                            domain=domain,
                            subject=subject,
                            predicate="resource_cost",
                            claim_summary=f"Cost: {val}",
                            source_type="help",
                            source_table="help_topics",
                            source_topic=primary_kw,
                            source_entity=subject,
                            source_text=s,
                            source_doc_hash=doc_hash,
                            parser_version=parser_version,
                            costs=costs,
                            is_ambiguous=amb,
                            ambiguity_reason=amb_reason,
                        )
                    )
                if amb or not costs:
                    unparsed.append(
                        {
                            "source_table": "help_topics",
                            "source_topic": primary_kw,
                            "source_entity": subject,
                            "segment_index": idx,
                            "raw_text": s,
                            "plain_text": s,
                            "text_hash": sha256_text(s),
                            "source_doc_hash": doc_hash,
                            "reason": "ambiguous_phrasing" if amb else "numeric_unknown",
                            "parser_version": parser_version,
                        }
                    )
                continue

            if label in ("duration", "lasts"):
                dur_sec, dur_uncertain = _parse_duration_or_cooldown_seconds(val)
                amb = line_amb or dur_uncertain
                amb_reason = line_amb_reason or ("duration_unspecified_or_formula" if dur_uncertain else None)
                _add_claim(
                    _make_claim_dict(
                        domain=domain,
                        subject=subject,
                        predicate="duration",
                        claim_summary=f"Duration: {val}",
                        source_type="help",
                        source_table="help_topics",
                        source_topic=primary_kw,
                        source_entity=subject,
                        source_text=s,
                        source_doc_hash=doc_hash,
                        parser_version=parser_version,
                        effects={"duration_sec": dur_sec, "duration_text": val},
                        is_ambiguous=amb,
                        ambiguity_reason=amb_reason,
                    )
                )
                if amb:
                    unparsed.append(
                        {
                            "source_table": "help_topics",
                            "source_topic": primary_kw,
                            "source_entity": subject,
                            "segment_index": idx,
                            "raw_text": s,
                            "plain_text": s,
                            "text_hash": sha256_text(s),
                            "source_doc_hash": doc_hash,
                            "reason": "ambiguous_phrasing",
                            "parser_version": parser_version,
                        }
                    )
                continue

            if label in ("cooldown", "delay", "wait", "lag"):
                cd_sec, cd_uncertain = _parse_duration_or_cooldown_seconds(val)
                amb = line_amb or cd_uncertain
                amb_reason = line_amb_reason or ("cooldown_unspecified_or_formula" if cd_uncertain else None)
                _add_claim(
                    _make_claim_dict(
                        domain=domain,
                        subject=subject,
                        predicate="cooldown",
                        claim_summary=f"Cooldown: {val}",
                        source_type="help",
                        source_table="help_topics",
                        source_topic=primary_kw,
                        source_entity=subject,
                        source_text=s,
                        source_doc_hash=doc_hash,
                        parser_version=parser_version,
                        restrictions={"cooldown_sec": cd_sec, "cooldown_text": val},
                        is_ambiguous=amb,
                        ambiguity_reason=amb_reason,
                    )
                )
                continue

            if label in ("prerequisite", "prerequisites", "requires", "requirement", "requirements"):
                prereqs = [p.strip() for p in re.split(r"\s*,\s*|\s+and\s+", val) if p.strip()]
                _add_claim(
                    _make_claim_dict(
                        domain=domain,
                        subject=subject,
                        predicate="prerequisite",
                        claim_summary=f"Requires: {val}",
                        source_type="help",
                        source_table="help_topics",
                        source_topic=primary_kw,
                        source_entity=subject,
                        source_text=s,
                        source_doc_hash=doc_hash,
                        parser_version=parser_version,
                        prerequisites=prereqs or [val],
                        is_ambiguous=line_amb,
                        ambiguity_reason=line_amb_reason,
                    )
                )
                continue

            if label in ("class", "classes", "restricted to"):
                classes = _match_known_classes(val)
                if classes:
                    is_neg = bool(_NEGATION_RE.search(val))
                    restr = (
                        {"forbidden_classes": classes}
                        if is_neg
                        else {"allowed_classes": classes}
                    )
                    _add_claim(
                        _make_claim_dict(
                            domain=domain,
                            subject=subject,
                            predicate="class_restriction",
                            claim_summary=f"Classes: {val}",
                            source_type="help",
                            source_table="help_topics",
                            source_topic=primary_kw,
                            source_entity=subject,
                            source_text=s,
                            source_doc_hash=doc_hash,
                            parser_version=parser_version,
                            restrictions=restr,
                            is_ambiguous=line_amb,
                            ambiguity_reason=line_amb_reason,
                        )
                    )
                    continue

            if label in ("race", "races"):
                races = _match_known_races(val)
                if races:
                    is_neg = bool(_NEGATION_RE.search(val))
                    restr = (
                        {"forbidden_races": races}
                        if is_neg
                        else {"allowed_races": races}
                    )
                    _add_claim(
                        _make_claim_dict(
                            domain=domain,
                            subject=subject,
                            predicate="race_restriction",
                            claim_summary=f"Races: {val}",
                            source_type="help",
                            source_table="help_topics",
                            source_topic=primary_kw,
                            source_entity=subject,
                            source_text=s,
                            source_doc_hash=doc_hash,
                            parser_version=parser_version,
                            restrictions=restr,
                            is_ambiguous=line_amb,
                            ambiguity_reason=line_amb_reason,
                        )
                    )
                    continue

            if label in ("align", "alignment", "alignment range"):
                aligns = _match_alignments(val)
                m_rng = re.search(r"(-?\d+)\s*(?:to|\.\.|\s-\s)\s*(-?\d+)", val)
                restr: dict[str, Any] = {}
                if aligns:
                    if _NEGATION_RE.search(val):
                        restr["forbidden_alignments"] = aligns
                    else:
                        restr["allowed_alignments"] = aligns
                if m_rng:
                    lo, hi = int(m_rng.group(1)), int(m_rng.group(2))
                    restr["alignment_range"] = [min(lo, hi), max(lo, hi)]
                if restr:
                    _add_claim(
                        _make_claim_dict(
                            domain=domain,
                            subject=subject,
                            predicate="alignment_restriction",
                            claim_summary=f"Alignment: {val}",
                            source_type="help",
                            source_table="help_topics",
                            source_topic=primary_kw,
                            source_entity=subject,
                            source_text=s,
                            source_doc_hash=doc_hash,
                            parser_version=parser_version,
                            restrictions=restr,
                            is_ambiguous=line_amb,
                            ambiguity_reason=line_amb_reason,
                        )
                    )
                    continue

        prose_lines.append(s)

    # Second pass: sentence-level prose extraction (conservative!)
    segments = _split_prose_segments(prose_lines)
    for seg_idx, seg in enumerate(segments):
        seg_low = seg.lower()
        seg_amb, seg_amb_reason = detect_ambiguity(seg)
        conds = extract_explicit_conditions(seg)
        extracted_from_seg = False

        # Skip pure unactionable flavor/chatter unless mechanical cues or ambiguity present
        has_mech_cue = bool(_MECHANICAL_CUE_RE.search(seg))

        # 1) Explicit alignment bounds in prose (e.g. "-1000 to 1000")
        m_align_rng = re.search(
            r"\balignment\b.*?(-?\d{2,4})\b.*?\b(?:to|through|and|-)\s*(-?\d{2,4})\b",
            seg_low,
        )
        if m_align_rng:
            lo, hi = int(m_align_rng.group(1)), int(m_align_rng.group(2))
            _add_claim(
                _make_claim_dict(
                    domain=domain,
                    subject=subject,
                    predicate="alignment_restriction",
                    claim_summary=seg,
                    source_type="help",
                    source_table="help_topics",
                    source_topic=primary_kw,
                    source_entity=subject,
                    source_text=seg,
                    source_doc_hash=doc_hash,
                    parser_version=parser_version,
                    restrictions={"alignment_range": [min(lo, hi), max(lo, hi)]},
                    is_ambiguous=seg_amb,
                    ambiguity_reason=seg_amb_reason,
                )
            )
            extracted_from_seg = True

        # 2) Explicit class/race/alignment restriction in prose
        classes_in_seg = conds.get("classes") or []
        races_in_seg = conds.get("races") or []
        aligns_in_seg = conds.get("alignments") or []
        is_restr_phrase = bool(
            re.search(
                r"\b(?:only|cannot|can't|may\s+not|must\s+be|restricted\s+to|forbidden|unable\s+to|instead\s+of)\b",
                seg_low,
            )
        )
        if is_restr_phrase and (classes_in_seg or races_in_seg or aligns_in_seg):
            is_neg = bool(_NEGATION_RE.search(seg_low))
            if classes_in_seg and re.search(r"\b(?:only|cannot|can't|may\s+not|must\s+be|restricted|forbidden|unable)\b", seg_low):
                restr_c = (
                    {"forbidden_classes": classes_in_seg}
                    if is_neg
                    else {"allowed_classes": classes_in_seg}
                )
                _add_claim(
                    _make_claim_dict(
                        domain=domain,
                        subject=subject,
                        predicate="class_restriction",
                        claim_summary=seg,
                        source_type="help",
                        source_table="help_topics",
                        source_topic=primary_kw,
                        source_entity=subject,
                        source_text=seg,
                        source_doc_hash=doc_hash,
                        parser_version=parser_version,
                        restrictions=restr_c,
                        is_ambiguous=seg_amb,
                        ambiguity_reason=seg_amb_reason,
                    )
                )
                extracted_from_seg = True
            elif races_in_seg and re.search(r"\b(?:only|cannot|can't|may\s+not|must\s+be|restricted|forbidden|unable)\b", seg_low):
                restr_r = (
                    {"forbidden_races": races_in_seg}
                    if is_neg
                    else {"allowed_races": races_in_seg}
                )
                _add_claim(
                    _make_claim_dict(
                        domain=domain,
                        subject=subject,
                        predicate="race_restriction",
                        claim_summary=seg,
                        source_type="help",
                        source_table="help_topics",
                        source_topic=primary_kw,
                        source_entity=subject,
                        source_text=seg,
                        source_doc_hash=doc_hash,
                        parser_version=parser_version,
                        restrictions=restr_r,
                        is_ambiguous=seg_amb,
                        ambiguity_reason=seg_amb_reason,
                    )
                )
                extracted_from_seg = True
            elif aligns_in_seg and not m_align_rng:
                restr_a = (
                    {"forbidden_alignments": aligns_in_seg}
                    if is_neg
                    else {"allowed_alignments": aligns_in_seg}
                )
                _add_claim(
                    _make_claim_dict(
                        domain=domain,
                        subject=subject,
                        predicate="alignment_restriction",
                        claim_summary=seg,
                        source_type="help",
                        source_table="help_topics",
                        source_topic=primary_kw,
                        source_entity=subject,
                        source_text=seg,
                        source_doc_hash=doc_hash,
                        parser_version=parser_version,
                        restrictions=restr_a,
                        is_ambiguous=seg_amb,
                        ambiguity_reason=seg_amb_reason,
                    )
                )
                extracted_from_seg = True

        # 3) Explicit cost in prose (e.g. "costs 25 mana", "drains 5 blood points")
        if re.search(r"\b(?:costs?|drains?|consumes?|spends?|uses?|takes?)\b", seg_low) and re.search(
            r"\b(?:mana|bp|blood|hp|mv|move|gold|copper|coins?)\b", seg_low
        ):
            costs, cost_amb = parse_explicit_costs(seg)
            if costs:
                amb = seg_amb or cost_amb
                amb_reason = seg_amb_reason or ("cost_amount_unspecified" if cost_amb else None)
                # Strip class/race context only if explicitly scoped in sentence
                _add_claim(
                    _make_claim_dict(
                        domain=domain,
                        subject=subject,
                        predicate="resource_cost",
                        claim_summary=seg,
                        source_type="help",
                        source_table="help_topics",
                        source_topic=primary_kw,
                        source_entity=subject,
                        source_text=seg,
                        source_doc_hash=doc_hash,
                        parser_version=parser_version,
                        conditions=conds,
                        costs=costs,
                        is_ambiguous=amb,
                        ambiguity_reason=amb_reason,
                    )
                )
                extracted_from_seg = True

        # 4) Explicit prerequisite in prose
        m_req = re.search(r"\b(?:requires?|must\s+(?:be|have|know|hold|carry)|prerequisite)\s+([^.;]+)", seg_low)
        if m_req and not extracted_from_seg:
            _add_claim(
                _make_claim_dict(
                    domain=domain,
                    subject=subject,
                    predicate="prerequisite",
                    claim_summary=seg,
                    source_type="help",
                    source_table="help_topics",
                    source_topic=primary_kw,
                    source_entity=subject,
                    source_text=seg,
                    source_doc_hash=doc_hash,
                    parser_version=parser_version,
                    conditions=conds,
                    prerequisites=[m_req.group(1).strip()],
                    is_ambiguous=seg_amb,
                    ambiguity_reason=seg_amb_reason,
                )
            )
            extracted_from_seg = True

        # 5) Explicit duration in prose (e.g. "corpse remains for 15 minutes", "lasts 10 ticks")
        m_dur = re.search(
            r"\b(?:lasts?|remains?(?:\s+for)?|decays?\s+(?:after|in)|duration(?:\s+of)?)\s+(?:for\s+)?(\d+(?:\.\d+)?\s*(?:seconds?|secs?|minutes?|mins?|hours?|hrs?|ticks?|rounds?|pulses?))",
            seg_low,
        )
        if m_dur and not extracted_from_seg:
            dur_txt = m_dur.group(1).strip()
            dur_sec, dur_unc = _parse_duration_or_cooldown_seconds(dur_txt)
            amb = seg_amb or dur_unc
            _add_claim(
                _make_claim_dict(
                    domain=domain,
                    subject=subject,
                    predicate="duration",
                    claim_summary=seg,
                    source_type="help",
                    source_table="help_topics",
                    source_topic=primary_kw,
                    source_entity=subject,
                    source_text=seg,
                    source_doc_hash=doc_hash,
                    parser_version=parser_version,
                    conditions=conds,
                    effects={"duration_sec": dur_sec, "duration_text": dur_txt},
                    is_ambiguous=amb,
                    ambiguity_reason=seg_amb_reason,
                )
            )
            extracted_from_seg = True

        # 6) Explicit effect / warning statement when mechanical action verb + clear assertion (conservatively flagged if ambiguous)
        if not extracted_from_seg and re.search(
            r"\b(?:transports?|teleports?|heals?|cures?|restores?|deals?|inflicts?|improves?|increases?|reduces?|grants?|protects?|prevents?|removes?|fatal|kills?\s+you|cannot\s+be\s+used|flee(?:ing)?\s+causes?)\b",
            seg_low,
        ):
            pred = "warning" if re.search(r"\b(?:fatal|warning|danger|beware|cannot\s+be\s+used|no-recall)\b", seg_low) else "effect"
            _add_claim(
                _make_claim_dict(
                    domain=domain,
                    subject=subject,
                    predicate=pred,
                    claim_summary=seg,
                    source_type="help",
                    source_table="help_topics",
                    source_topic=primary_kw,
                    source_entity=subject,
                    source_text=seg,
                    source_doc_hash=doc_hash,
                    parser_version=parser_version,
                    conditions=conds,
                    effects={"summary": seg},
                    is_ambiguous=seg_amb,
                    ambiguity_reason=seg_amb_reason,
                )
            )
            extracted_from_seg = True

        # Retain ambiguous phrasing & any unparsed text cleanly so nothing is lost
        if seg_amb:
            unparsed.append(
                {
                    "source_table": "help_topics",
                    "source_topic": primary_kw,
                    "source_entity": subject,
                    "segment_index": seg_idx,
                    "raw_text": seg,
                    "plain_text": seg,
                    "text_hash": sha256_text(seg),
                    "source_doc_hash": doc_hash,
                    "reason": "ambiguous_phrasing",
                    "parser_version": parser_version,
                }
            )
        elif not extracted_from_seg:
            unparsed.append(
                {
                    "source_table": "help_topics",
                    "source_topic": primary_kw,
                    "source_entity": subject,
                    "segment_index": seg_idx,
                    "raw_text": seg,
                    "plain_text": seg,
                    "text_hash": sha256_text(seg),
                    "source_doc_hash": doc_hash,
                    "reason": "unparsed_mechanic" if has_mech_cue else "unparsed_text",
                    "parser_version": parser_version,
                }
            )

    return {
        "primary_keyword": primary_kw,
        "source_doc_hash": doc_hash,
        "claims": claims,
        "unparsed_segments": unparsed,
        "skipped_reason": None,
    }


class KnowledgeManager:
    """Persistent provenance-aware knowledge extraction, player-claim, and evidence API."""

    def __init__(
        self,
        db: BotDatabase,
        *,
        clock: Optional[Callable[[], float]] = None,
        parser_version: str = HELP_EXTRACTOR_PARSER_VERSION,
    ) -> None:
        self.db = db
        self._clock = clock
        self.parser_version = parser_version

    def _now_epoch(self, override: Optional[float] = None) -> Optional[float]:
        if override is not None and not isinstance(override, bool):
            f = float(override)
            if math.isfinite(f):
                return f
        if self._clock is not None:
            f = float(self._clock())
            if math.isfinite(f):
                return f
        return None

    def _link_conflicts_for_claim(
        self,
        claim: dict[str, Any],
        *,
        observed_at_utc: Optional[float] = None,
    ) -> list[int]:
        if not claim.get("active", True):
            return []
        peers = self.db.query_knowledge_claims(
            conflict_slot_key=str(claim["conflict_slot_key"]),
            include_inactive=False,
            include_evidence=False,
            limit=200,
        )
        linked_ids: list[int] = []
        cid = int(claim["id"])
        for peer in peers:
            pid = int(peer["id"])
            if pid == cid:
                continue
            reason = detect_claim_conflict(claim, peer)
            if reason is not None:
                if self.db.link_conflicting_knowledge_claims(
                    cid, pid, reason=reason, observed_at_utc=observed_at_utc
                ):
                    linked_ids.append(pid)
        return linked_ids

    def extract_help_topic(self, topic: dict[str, Any]) -> dict[str, Any]:
        """Extract candidate claims and unparsed/ambiguous segments from one help_topics row."""
        now_f = self._now_epoch()
        parsed = extract_candidates_from_help_topic(topic, parser_version=self.parser_version)
        created = 0
        duplicate = 0
        unchanged = 0
        ambiguous = 0
        conflicts_linked = 0
        unparsed_saved = 0

        for cand in parsed["claims"]:
            res = self.db.upsert_knowledge_claim(
                claim_key=cand["claim_key"],
                conflict_slot_key=cand["conflict_slot_key"],
                assertion_sig=cand["assertion_sig"],
                domain=cand["domain"],
                subject=cand["subject"],
                norm_subject=cand["norm_subject"],
                predicate=cand["predicate"],
                claim_summary=cand["claim_summary"],
                source_type="help",
                source_table="help_topics",
                source_topic=cand["source_topic"],
                source_entity=cand["source_entity"],
                source_text=cand["source_text"],
                source_text_hash=cand["source_text_hash"],
                source_doc_hash=cand["source_doc_hash"],
                parser_version=cand["parser_version"],
                applicable_class=cand["applicable_class"],
                applicable_race=cand["applicable_race"],
                applicable_alignment=cand["applicable_alignment"],
                applicable_min_level=cand["applicable_min_level"],
                applicable_max_level=cand["applicable_max_level"],
                applicable_context=cand["applicable_context"],
                conditions=cand["conditions"],
                prerequisites=cand["prerequisites"],
                costs=cand["costs"],
                effects=cand["effects"],
                restrictions=cand["restrictions"],
                is_ambiguous=cand["is_ambiguous"],
                ambiguity_reason=cand["ambiguity_reason"],
                metadata=cand["metadata"],
                observed_at_utc=now_f,
            )
            act = res.get("action")
            if act == "created":
                created += 1
            elif act == "duplicate":
                duplicate += 1
            else:
                unchanged += 1
            if res.get("is_ambiguous"):
                ambiguous += 1
            linked = self._link_conflicts_for_claim(res, observed_at_utc=now_f)
            conflicts_linked += len(linked)

        for seg in parsed["unparsed_segments"]:
            self.db.upsert_knowledge_unparsed_segment(
                source_table=seg["source_table"],
                source_topic=seg["source_topic"],
                source_entity=seg["source_entity"],
                segment_index=seg["segment_index"],
                raw_text=seg["raw_text"],
                plain_text=seg["plain_text"],
                text_hash=seg["text_hash"],
                source_doc_hash=seg["source_doc_hash"],
                reason=seg["reason"],
                parser_version=seg["parser_version"],
                captured_at_utc=now_f,
            )
            unparsed_saved += 1

        return {
            "primary_keyword": parsed["primary_keyword"],
            "source_doc_hash": parsed["source_doc_hash"],
            "skipped_reason": parsed["skipped_reason"],
            "claims_extracted": len(parsed["claims"]),
            "claims_created": created,
            "claims_duplicate": duplicate,
            "claims_unchanged": unchanged,
            "ambiguous_claims": ambiguous,
            "conflicts_linked": conflicts_linked,
            "unparsed_segments_saved": unparsed_saved,
        }

    def extract_from_all_help_topics(self) -> dict[str, Any]:
        """Conservatively extract claims from all stored help_topics rows with bodies."""
        topics = self.db.get_all_help_topics_with_body()
        total_row = self.db.conn.execute("SELECT COUNT(*) AS c FROM help_topics").fetchone()
        topics_total = int(total_row["c"]) if total_row else 0

        summary = {
            "help_topics_total": topics_total,
            "help_topics_with_body": len(topics),
            "claims_extracted": 0,
            "claims_created": 0,
            "claims_duplicate": 0,
            "claims_unchanged": 0,
            "ambiguous_claims": 0,
            "conflicts_linked": 0,
            "unparsed_segments_saved": 0,
        }
        for topic in topics:
            r = self.extract_help_topic(topic)
            summary["claims_extracted"] += r["claims_extracted"]
            summary["claims_created"] += r["claims_created"]
            summary["claims_duplicate"] += r["claims_duplicate"]
            summary["claims_unchanged"] += r["claims_unchanged"]
            summary["ambiguous_claims"] += r["ambiguous_claims"]
            summary["conflicts_linked"] += r["conflicts_linked"]
            summary["unparsed_segments_saved"] += r["unparsed_segments_saved"]
        return summary

    def submit_player_claim(
        self,
        source_text: str,
        *,
        player_name: str,
        subject: str,
        domain: str = "player_tip",
        predicate: str = "mechanic_assertion",
        claim_summary: Optional[str] = None,
        source_topic: Optional[str] = None,
        conditions: Optional[dict[str, Any]] = None,
        prerequisites: Optional[list[Any]] = None,
        costs: Optional[dict[str, Any]] = None,
        effects: Optional[dict[str, Any]] = None,
        restrictions: Optional[dict[str, Any]] = None,
        parser_version: str = PLAYER_CLAIM_PARSER_VERSION,
        metadata: Optional[dict[str, Any]] = None,
        observed_at_utc: Optional[float] = None,
        is_ambiguous: Optional[bool] = None,
        ambiguity_reason: Optional[str] = None,
    ) -> dict[str, Any]:
        """Store a player-supplied claim verbatim with optional structured conditions.

        Player-supplied claims are ALWAYS marked unverified (or ambiguous if hedged)
        until corroborated by empirical/experimental observations.
        """
        verbatim = str(source_text or "")
        if not verbatim.strip():
            raise ValueError("Player claim source_text must be non-empty")
        speaker = str(player_name or "").strip() or "unknown_player"
        clean_subject = str(subject or "").strip()
        if not clean_subject:
            raise ValueError("Player claim subject must be non-empty")
        clean_domain = (domain or "player_tip").strip().lower()
        clean_pred = (predicate or "mechanic_assertion").strip().lower()
        summary_txt = (claim_summary or verbatim).strip()

        eff_costs = dict(costs or {})
        eff_effects = dict(effects or {})
        eff_restr = dict(restrictions or {})
        eff_prereqs = list(prerequisites or [])
        norm_cond, scalar = normalize_conditions(conditions)

        # Conservative cost extraction if caller tagged predicate='resource_cost' without dict
        cost_amb = False
        if clean_pred == "resource_cost" and not eff_costs:
            parsed_c, cost_amb = parse_explicit_costs(verbatim)
            if parsed_c:
                eff_costs = parsed_c

        is_amb, amb_reason = detect_ambiguity(verbatim)
        if cost_amb:
            is_amb = True
            amb_reason = amb_reason or "cost_amount_unspecified"
        if is_ambiguous is True:
            is_amb = True
            amb_reason = ambiguity_reason or amb_reason or "player_marked_uncertain"
        elif is_ambiguous is False and not is_amb:
            amb_reason = None

        claim_key, conflict_slot_key, assertion_sig = build_claim_identity(
            domain=clean_domain,
            subject=clean_subject,
            predicate=clean_pred,
            claim_summary=summary_txt,
            conditions=norm_cond,
            prerequisites=eff_prereqs,
            costs=eff_costs,
            effects=eff_effects,
            restrictions=eff_restr,
            applicable_min_level=scalar["applicable_min_level"],
            applicable_max_level=scalar["applicable_max_level"],
        )
        now_f = self._now_epoch(observed_at_utc)
        claim = self.db.upsert_knowledge_claim(
            claim_key=claim_key,
            conflict_slot_key=conflict_slot_key,
            assertion_sig=assertion_sig,
            domain=clean_domain,
            subject=clean_subject,
            norm_subject=normalize_subject(clean_subject),
            predicate=clean_pred,
            claim_summary=summary_txt,
            source_type="player",
            source_table="player_input",
            source_topic=(source_topic or clean_subject).strip(),
            source_entity=clean_subject,
            source_text=verbatim,
            source_text_hash=sha256_text(verbatim),
            source_doc_hash=None,
            parser_version=parser_version,
            speaker=speaker,
            applicable_class=scalar["applicable_class"],
            applicable_race=scalar["applicable_race"],
            applicable_alignment=scalar["applicable_alignment"],
            applicable_min_level=scalar["applicable_min_level"],
            applicable_max_level=scalar["applicable_max_level"],
            applicable_context=scalar["applicable_context"],
            conditions=norm_cond,
            prerequisites=eff_prereqs,
            costs=eff_costs,
            effects=eff_effects,
            restrictions=eff_restr,
            is_ambiguous=is_amb,
            ambiguity_reason=amb_reason,
            metadata={**(metadata or {}), "submitted_by": speaker},
            observed_at_utc=now_f,
            supersede_same_topic_revisions=False,
        )
        linked = self._link_conflicts_for_claim(claim, observed_at_utc=now_f)
        if linked:
            refreshed = self.db.get_knowledge_claim(int(claim["id"]), include_evidence=True)
            assert refreshed is not None
            refreshed["action"] = claim.get("action")
            return refreshed
        return claim

    def update_claim(
        self,
        claim_id: int,
        *,
        source_text: Optional[str] = None,
        claim_summary: Optional[str] = None,
        conditions: Optional[dict[str, Any]] = None,
        prerequisites: Optional[list[Any]] = None,
        costs: Optional[dict[str, Any]] = None,
        effects: Optional[dict[str, Any]] = None,
        restrictions: Optional[dict[str, Any]] = None,
        parser_version: Optional[str] = None,
        update_reason: str = "claim_revised",
        speaker: Optional[str] = None,
        observed_at_utc: Optional[float] = None,
    ) -> dict[str, Any]:
        existing = self.db.get_knowledge_claim(claim_id, include_evidence=False)
        if existing is None:
            raise KeyError(f"Unknown knowledge_claims id: {claim_id}")

        new_src_text = source_text if source_text is not None else existing["source_text"]
        new_summary = claim_summary if claim_summary is not None else (
            source_text.strip() if source_text is not None else existing["claim_summary"]
        )
        new_cond_raw = conditions if conditions is not None else existing["conditions"]
        norm_cond, scalar = normalize_conditions(new_cond_raw)
        new_prereq = prerequisites if prerequisites is not None else existing["prerequisites"]
        new_costs = costs if costs is not None else existing["costs"]
        new_effects = effects if effects is not None else existing["effects"]
        new_restr = restrictions if restrictions is not None else existing["restrictions"]
        is_amb, amb_reason = detect_ambiguity(new_src_text)

        ckey, slot, asig = build_claim_identity(
            domain=existing["domain"],
            subject=existing["subject"],
            predicate=existing["predicate"],
            claim_summary=new_summary,
            conditions=norm_cond,
            prerequisites=new_prereq,
            costs=new_costs,
            effects=new_effects,
            restrictions=new_restr,
            applicable_min_level=scalar["applicable_min_level"],
            applicable_max_level=scalar["applicable_max_level"],
        )
        now_f = self._now_epoch(observed_at_utc)
        updated = self.db.update_knowledge_claim(
            claim_id,
            source_text=new_src_text,
            source_text_hash=sha256_text(new_src_text),
            claim_summary=new_summary,
            claim_key=ckey,
            conflict_slot_key=slot,
            assertion_sig=asig,
            parser_version=parser_version or existing["parser_version"],
            conditions=norm_cond,
            prerequisites=new_prereq,
            costs=new_costs,
            effects=new_effects,
            restrictions=new_restr,
            applicable_class=scalar["applicable_class"],
            applicable_race=scalar["applicable_race"],
            applicable_alignment=scalar["applicable_alignment"],
            applicable_min_level=scalar["applicable_min_level"],
            applicable_max_level=scalar["applicable_max_level"],
            applicable_context=scalar["applicable_context"],
            is_ambiguous=is_amb,
            ambiguity_reason=amb_reason,
            update_reason=update_reason,
            speaker=speaker,
            observed_at_utc=now_f,
        )
        self._link_conflicts_for_claim(updated, observed_at_utc=now_f)
        refreshed = self.db.get_knowledge_claim(int(claim_id), include_evidence=True)
        assert refreshed is not None
        refreshed["action"] = "updated"
        return refreshed

    def record_corroboration(
        self,
        claim_id: int,
        *,
        source_text: str,
        source_type: str = "empirical",
        source_topic: Optional[str] = None,
        source_entity: Optional[str] = None,
        conditions: Optional[dict[str, Any]] = None,
        details: Optional[dict[str, Any]] = None,
        observed_at_utc: Optional[float] = None,
    ) -> dict[str, Any]:
        return self.db.record_knowledge_claim_evidence(
            claim_id,
            relation="corroborates",
            source_type=source_type,
            source_text=source_text,
            source_topic=source_topic,
            source_entity=source_entity,
            conditions=conditions,
            details=details,
            observed_at_utc=self._now_epoch(observed_at_utc),
        )

    def record_refutation(
        self,
        claim_id: int,
        *,
        source_text: str,
        source_type: str = "empirical",
        source_topic: Optional[str] = None,
        source_entity: Optional[str] = None,
        conditions: Optional[dict[str, Any]] = None,
        details: Optional[dict[str, Any]] = None,
        observed_at_utc: Optional[float] = None,
    ) -> dict[str, Any]:
        return self.db.record_knowledge_claim_evidence(
            claim_id,
            relation="refutes",
            source_type=source_type,
            source_text=source_text,
            source_topic=source_topic,
            source_entity=source_entity,
            conditions=conditions,
            details=details,
            observed_at_utc=self._now_epoch(observed_at_utc),
        )

    def get_claim(self, claim_id: int, *, include_evidence: bool = True) -> Optional[dict[str, Any]]:
        return self.db.get_knowledge_claim(claim_id, include_evidence=include_evidence)

    def query_claims(self, **kwargs: Any) -> list[dict[str, Any]]:
        return self.db.query_knowledge_claims(**kwargs)

    def get_conflicts(self, subject: Optional[str] = None) -> list[dict[str, Any]]:
        return self.db.query_knowledge_claims(
            subject=subject,
            has_conflict=True,
            include_evidence=True,
        )

    def get_ambiguous_claims(self, source_topic: Optional[str] = None) -> list[dict[str, Any]]:
        return self.db.query_knowledge_claims(
            source_topic=source_topic,
            is_ambiguous=True,
            include_evidence=True,
        )

    def get_unparsed_segments(
        self,
        source_topic: Optional[str] = None,
        *,
        reason: Optional[str] = None,
        include_resolved: bool = False,
    ) -> list[dict[str, Any]]:
        return self.db.get_knowledge_unparsed_segments(
            source_topic=source_topic,
            reason=reason,
            include_resolved=include_resolved,
        )

    def get_coverage_summary(self) -> dict[str, Any]:
        return self.db.get_knowledge_claims_summary()

    def seed_player_claims(
        self,
        *,
        player_name: str = "player_brief",
        observed_at_utc: Optional[float] = None,
    ) -> dict[str, Any]:
        """Idempotently seed all Phase 3B player-supplied claims via submit_player_claim()."""
        return seed_player_knowledge(
            self,
            player_name=player_name,
            observed_at_utc=observed_at_utc,
        )


PHASE3B_PLAYER_CLAIM_SEEDS: tuple[dict[str, Any], ...] = (
    # 1. Theodore Dobbins (Knat wandering shopkeeper & safe rooms)
    {
        "seed_key": "1a_theodore_role_and_location",
        "claim_group": 1,
        "subject": "Theodore Dobbins",
        "domain": "world_entity",
        "predicate": "npc_role_and_location",
        "source_text": "Theodore Dobbins is a wandering shopkeeper in Knat.",
        "conditions": {"context": "knat"},
        "effects": {"role": "wandering_shopkeeper", "area": "Knat", "mobile": True},
        "is_ambiguous": False,
    },
    {
        "seed_key": "1b_theodore_estimated_level",
        "claim_group": 1,
        "subject": "Theodore Dobbins",
        "domain": "world_entity",
        "predicate": "estimated_level",
        "source_text": "Theodore Dobbins is estimated by the player to be approximately level 100.",
        "conditions": {"context": "knat"},
        "effects": {"estimated_level": 100, "approximate": True},
        "is_ambiguous": True,
        "ambiguity_reason": "player_estimate_approximately_level_100",
    },
    {
        "seed_key": "1c_theodore_shopkeeper_safe_room",
        "claim_group": 1,
        "subject": "Theodore Dobbins",
        "domain": "combat_mechanic",
        "predicate": "combat_restriction",
        "source_text": (
            "He cannot be killed while inside shopkeeper rooms because those rooms are safe rooms. "
            "The bot must wait for him to leave before attempting to kill him."
        ),
        "conditions": {"context": "shopkeeper_safe_room"},
        "restrictions": {
            "safe_room_combat_prohibited": True,
            "must_wait_until_leaves_shop_room": True,
        },
        "is_ambiguous": False,
    },
    # 2. Death spell attempts & scribed Death scrolls vs Theodore
    {
        "seed_key": "2a_death_spell_theodore_success_rate",
        "claim_group": 2,
        "subject": "death spell",
        "domain": "spell",
        "predicate": "estimated_success_rate",
        "source_text": (
            "Death spell attempts against Theodore succeed approximately 20–25% of the time, "
            "according to the player's estimate."
        ),
        "conditions": {"target": "theodore dobbins"},
        "effects": {
            "estimated_success_rate_pct_min": 20,
            "estimated_success_rate_pct_max": 25,
            "approximate": True,
        },
        "is_ambiguous": True,
        "ambiguity_reason": "player_estimate_approximately_20_to_25_pct",
    },
    {
        "seed_key": "2b_death_spell_consumes_blood",
        "claim_group": 2,
        "subject": "death spell",
        "domain": "spell",
        "predicate": "resource_cost",
        "source_text": "Each attempt consumes blood.",
        "conditions": {"target": "theodore dobbins"},
        "costs": {"bp_unknown_amount": "Each attempt consumes blood."},
        "is_ambiguous": True,
        "ambiguity_reason": "cost_amount_unspecified",
    },
    {
        "seed_key": "2c_scribed_death_scrolls_workaround",
        "claim_group": 2,
        "subject": "scribed death scroll",
        "domain": "consumable",
        "predicate": "workaround_utility",
        "source_text": "Scribed Death scrolls are a useful workaround.",
        "conditions": {"target": "theodore dobbins"},
        "effects": {
            "workaround_for": "death spell",
            "mechanism": "scribed_scroll_alternative",
        },
        "is_ambiguous": False,
    },
    {
        "seed_key": "2d_death_spell_requires_repeated_trials",
        "claim_group": 2,
        "subject": "death spell",
        "domain": "experimental_requirement",
        "predicate": "verification_requirement",
        "source_text": (
            "The success rate must be independently measured through repeated trials "
            "before being treated as reliable."
        ),
        "conditions": {"target": "theodore dobbins"},
        "restrictions": {"requires_repeated_trials_before_reliance": True},
        "is_ambiguous": False,
    },
    # 3. Theodore's corpse contents & nesting hazard
    {
        "seed_key": "3a_theodore_corpse_contents",
        "claim_group": 3,
        "subject": "Theodore Dobbins",
        "domain": "death_corpse",
        "predicate": "corpse_contents",
        "source_text": (
            "Upon Theodore's death, his corpse contains all items, including the original item "
            "given to him and the gold spent."
        ),
        "effects": {
            "contains_all_items": True,
            "includes_original_item_given": True,
            "includes_gold_spent": True,
        },
        "is_ambiguous": False,
    },
    {
        "seed_key": "3b_theodore_corpse_nesting_hazard",
        "claim_group": 3,
        "subject": "Theodore Dobbins",
        "domain": "death_corpse",
        "predicate": "corpse_looting_hazard",
        "source_text": (
            "Other mobs can pick up and nest his corpse, so it must be looted promptly."
        ),
        "restrictions": {
            "other_mobs_can_pickup_and_nest_corpse": True,
            "requires_prompt_looting": True,
        },
        "is_ambiguous": False,
    },
    # 4. NPC thieves
    {
        "seed_key": "4a_npc_thief_steals_carried_gold_no_bags",
        "claim_group": 4,
        "subject": "npc thief",
        "domain": "combat_mechanic",
        "predicate": "steal_mechanic",
        "source_text": (
            "NPC thieves steal gold only, directly from the victim's total carried gold; "
            "gold cannot be stored in bags."
        ),
        "effects": {
            "steals": "gold_only",
            "source_pool": "victim_total_carried_gold",
        },
        "restrictions": {"gold_cannot_be_stored_in_bags": True},
        "is_ambiguous": False,
    },
    {
        "seed_key": "4b_npc_thief_transfers_stolen_gold",
        "claim_group": 4,
        "subject": "npc thief",
        "domain": "economy",
        "predicate": "stolen_gold_transfer",
        "source_text": "Stolen gold disappears from the victim and is transferred to the thief.",
        "effects": {"victim_loses_gold": True, "thief_receives_gold": True},
        "is_ambiguous": False,
    },
    {
        "seed_key": "4c_npc_thief_invisibility_and_uncertain_echo",
        "claim_group": 4,
        "subject": "npc thief",
        "domain": "world_entity",
        "predicate": "stealth_and_echo",
        "source_text": (
            "Thieves are often invisible and may produce a room echo, "
            "though the player is uncertain about the echo."
        ),
        "effects": {"often_invisible": True, "room_echo_uncertain": True},
        "is_ambiguous": True,
        "ambiguity_reason": "frequency_and_echo_uncertain",
    },
    {
        "seed_key": "4d_npc_thief_respawn_and_non_aggressive",
        "claim_group": 4,
        "subject": "npc thief",
        "domain": "world_entity",
        "predicate": "behavior_and_respawn",
        "source_text": "They respawn after death and are non-aggressive unless attacked.",
        "effects": {"respawns_after_death": True, "non_aggressive_unless_attacked": True},
        "is_ambiguous": False,
    },
    # 5. Player thief class stealing
    {
        "seed_key": "5a_player_thief_gold_stealing",
        "claim_group": 5,
        "subject": "steal",
        "domain": "skill",
        "predicate": "class_ability",
        "source_text": (
            "Player characters of the thief class have a similar gold-stealing ability "
            "usable against other players and mobs."
        ),
        "conditions": {"class_name": "Thief"},
        "effects": {"steals_gold": True, "usable_against": ["players", "mobs"]},
        "is_ambiguous": False,
    },
    # 6. Separate Dwarf Blacksmith above Blackmoor
    {
        "seed_key": "6a_dwarf_blacksmith_location_distinct",
        "claim_group": 6,
        "subject": "dwarf blacksmith",
        "domain": "world_entity",
        "predicate": "npc_role_and_location",
        "source_text": (
            "A separate dwarf blacksmith lives in a dwarven village above Blackmoor."
        ),
        "conditions": {"context": "dwarven village above Blackmoor"},
        "effects": {
            "role": "blacksmith",
            "race": "dwarf",
            "location": "dwarven village above Blackmoor",
        },
        "restrictions": {"distinct_from": "theodore dobbins"},
        "is_ambiguous": False,
    },
    {
        "seed_key": "6b_dwarf_blacksmith_estimated_level",
        "claim_group": 6,
        "subject": "dwarf blacksmith",
        "domain": "world_entity",
        "predicate": "estimated_level",
        "source_text": "The player estimates his level at approximately 50–60.",
        "conditions": {"context": "dwarven village above Blackmoor"},
        "effects": {
            "estimated_level_min": 50,
            "estimated_level_max": 60,
            "approximate": True,
        },
        "is_ambiguous": True,
        "ambiguity_reason": "player_estimate_approximately_50_to_60",
    },
    {
        "seed_key": "6c_dwarf_blacksmith_repair_removed_eq",
        "claim_group": 6,
        "subject": "dwarf blacksmith",
        "domain": "economy",
        "predicate": "equipment_repair_mechanic",
        "source_text": (
            "He repairs damaged equipment when it is removed; "
            "equipment condition can be inspected with 'eq'."
        ),
        "conditions": {"context": "dwarven village above Blackmoor"},
        "prerequisites": ["remove damaged equipment before repair"],
        "effects": {"repairs_damaged_equipment": True, "condition_command": "eq"},
        "is_ambiguous": False,
    },
    {
        "seed_key": "6d_dwarf_blacksmith_repair_gold_cost",
        "claim_group": 6,
        "subject": "dwarf blacksmith",
        "domain": "economy",
        "predicate": "resource_cost",
        "source_text": "Repairs cost gold.",
        "conditions": {"context": "dwarven village above Blackmoor"},
        "costs": {"gold_unknown_amount": "Repairs cost gold."},
        "is_ambiguous": True,
        "ambiguity_reason": "cost_amount_unspecified",
    },
    {
        "seed_key": "6e_dwarf_blacksmith_uncertain_gold_recovery",
        "claim_group": 6,
        "subject": "dwarf blacksmith",
        "domain": "economy",
        "predicate": "gold_recovery_hypothesis",
        "source_text": (
            "The player believes that wearing the repaired equipment and killing the blacksmith "
            "allows recovery of the gold spent."
        ),
        "conditions": {"context": "dwarven village above Blackmoor"},
        "prerequisites": ["wear repaired equipment", "kill dwarf blacksmith"],
        "effects": {
            "recover_repair_gold_spent": True,
            "uncertain_player_belief": True,
        },
        "restrictions": {"distinct_from": "theodore dobbins"},
        "is_ambiguous": True,
        "ambiguity_reason": "uncertain_player_belief_requires_verification",
    },
    # 7. Charisma & merchant pricing
    {
        "seed_key": "7a_charisma_affects_merchant_costs",
        "claim_group": 7,
        "subject": "charisma",
        "domain": "economy",
        "predicate": "merchant_cost_modifier",
        "source_text": "Charisma affects merchant costs; exact formula and scope are unknown.",
        "effects": {
            "affects_merchant_costs": True,
            "formula_known": False,
            "scope_known": False,
        },
        "is_ambiguous": True,
        "ambiguity_reason": "exact_formula_and_scope_unknown",
    },
    # 8. Potions vs Scrolls stomach/consumption limit
    {
        "seed_key": "8a_potion_stomach_timer_consumption_limit",
        "claim_group": 8,
        "subject": "potion",
        "domain": "consumable",
        "predicate": "consumption_limit",
        "source_text": (
            "Potions fill the player's stomach and are subject to a timer and consumption limit. "
            "Exact thresholds and timing are unknown."
        ),
        "restrictions": {
            "fills_stomach": True,
            "has_timer": True,
            "has_consumption_limit": True,
            "thresholds_known": False,
            "timing_known": False,
        },
        "is_ambiguous": True,
        "ambiguity_reason": "exact_thresholds_and_timing_unknown",
    },
    {
        "seed_key": "8b_scroll_exempt_from_potion_limit",
        "claim_group": 8,
        "subject": "scroll",
        "domain": "consumable",
        "predicate": "consumption_limit_exemption",
        "source_text": "Scrolls do not share this potion limit.",
        "effects": {"shares_potion_stomach_limit": False},
        "is_ambiguous": False,
    },
    # 9. Hidden Millennium item in Sands of Fire
    {
        "seed_key": "9a_sands_of_fire_millennium_mage_item_lead",
        "claim_group": 9,
        "subject": "millennium item",
        "domain": "item_lead",
        "predicate": "hidden_gear_lead",
        "source_text": (
            "The player reports that a hidden Millennium item in Sands of Fire is good for mages. "
            "Its exact location, acquisition method, and item identity are unknown."
        ),
        "conditions": {"class_name": "Mage", "context": "Sands of Fire"},
        "effects": {
            "area": "Sands of Fire",
            "hidden": True,
            "beneficial_for_class": "Mage",
            "location_known": False,
            "acquisition_method_known": False,
            "item_identity_known": False,
        },
        "is_ambiguous": True,
        "ambiguity_reason": "location_acquisition_and_identity_unknown",
    },
    # 10. Unidentified leads
    {
        "seed_key": "10a_lead_endgame_mounts",
        "claim_group": 10,
        "subject": "endgame mounts",
        "domain": "exploration_lead",
        "predicate": "unidentified_lead",
        "source_text": (
            "The player reports powerful endgame mounts; "
            "this is a lead requiring further identification, not an established detailed mechanic."
        ),
        "effects": {"lead_category": "endgame_mounts", "requires_identification": True},
        "is_ambiguous": True,
        "ambiguity_reason": "unidentified_lead_not_established_mechanic",
    },
    {
        "seed_key": "10b_lead_bag_burning_mobs",
        "claim_group": 10,
        "subject": "bag-burning mobs",
        "domain": "hazard_lead",
        "predicate": "unidentified_lead",
        "source_text": (
            "The player reports mobs that can burn bags; "
            "this is a lead requiring further identification, not an established detailed mechanic."
        ),
        "effects": {"lead_category": "bag_burning_mobs", "requires_identification": True},
        "is_ambiguous": True,
        "ambiguity_reason": "unidentified_lead_not_established_mechanic",
    },
    {
        "seed_key": "10c_lead_high_resale_money_making_equipment",
        "claim_group": 10,
        "subject": "high-resale equipment",
        "domain": "economy_lead",
        "predicate": "unidentified_lead",
        "source_text": (
            "The player reports equipment with unusually high resale value or exploitable "
            "money-making behavior; this is a lead requiring further identification, "
            "not an established detailed mechanic."
        ),
        "effects": {
            "lead_category": "high_resale_or_money_making_equipment",
            "requires_identification": True,
        },
        "is_ambiguous": True,
        "ambiguity_reason": "unidentified_lead_not_established_mechanic",
    },
)


def seed_player_knowledge(
    target: KnowledgeManager | BotDatabase,
    *,
    player_name: str = "player_brief",
    observed_at_utc: Optional[float] = None,
) -> dict[str, Any]:
    """Reproducibly and idempotently seed Phase 3B player-supplied claims via submit_player_claim()."""
    if isinstance(target, KnowledgeManager):
        km = target
    elif isinstance(target, BotDatabase):
        km = KnowledgeManager(target)
    else:
        raise TypeError(f"Expected KnowledgeManager or BotDatabase, got {type(target).__name__}")

    created = 0
    duplicate = 0
    unchanged = 0
    claim_ids: list[int] = []
    by_seed_key: dict[str, int] = {}
    by_status: dict[str, int] = {}

    for spec in PHASE3B_PLAYER_CLAIM_SEEDS:
        claim = km.submit_player_claim(
            spec["source_text"],
            player_name=player_name,
            subject=spec["subject"],
            domain=spec["domain"],
            predicate=spec["predicate"],
            source_topic=spec["subject"],
            conditions=spec.get("conditions"),
            prerequisites=spec.get("prerequisites"),
            costs=spec.get("costs"),
            effects=spec.get("effects"),
            restrictions=spec.get("restrictions"),
            parser_version=PLAYER_CLAIM_PARSER_VERSION,
            metadata={
                "seed_key": spec["seed_key"],
                "seed_version": PLAYER_KNOWLEDGE_SEED_VERSION,
                "claim_group": spec["claim_group"],
            },
            observed_at_utc=observed_at_utc,
            is_ambiguous=spec.get("is_ambiguous"),
            ambiguity_reason=spec.get("ambiguity_reason"),
        )
        cid = int(claim["id"])
        claim_ids.append(cid)
        by_seed_key[spec["seed_key"]] = cid
        status = str(claim["verification_status"])
        by_status[status] = by_status.get(status, 0) + 1
        act = claim.get("action")
        if act == "created":
            created += 1
        elif act == "duplicate":
            duplicate += 1
        else:
            unchanged += 1

    return {
        "seed_version": PLAYER_KNOWLEDGE_SEED_VERSION,
        "seed_count": len(PHASE3B_PLAYER_CLAIM_SEEDS),
        "claims_created": created,
        "claims_duplicate": duplicate,
        "claims_unchanged": unchanged,
        "claim_ids": claim_ids,
        "by_seed_key": by_seed_key,
        "by_status": by_status,
    }


if __name__ == "__main__":
    import argparse

    ap = argparse.ArgumentParser(description="Seed Phase 3B player-supplied DoD knowledge claims.")
    ap.add_argument("--db", default="dod_master.db", help="Path to SQLite database")
    ap.add_argument("--player", default="player_brief", help="Speaker label for seeded claims")
    args = ap.parse_args()

    _db = BotDatabase(args.db)
    try:
        res = seed_player_knowledge(_db, player_name=args.player)
        print(json.dumps(res, indent=2, sort_keys=True))
    finally:
        _db.close()

