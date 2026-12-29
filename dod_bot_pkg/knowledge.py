"""Provenance-aware knowledge extraction, empirical/experimental learning, and runtime guidance API.

Python 3.10+ stdlib only.
Help-extracted and player-supplied claims always start unverified (or ambiguous) and retain
full provenance links back to source documents, speakers, timestamps, and evidence records.
Empirical observations and replicated controlled experiments corroborate, refute, and override
contradicted help/player claims for live decision-making.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from typing import Any, Callable, Optional

from dod_bot_pkg.config import KNOWN_CLASSES, KNOWN_RACES
from dod_bot_pkg.db import BotDatabase
from dod_bot_pkg.parser import normalize_boxed_help_text, strip_ansi

HELP_EXTRACTOR_PARSER_VERSION = "phase3a_help_v1"
PLAYER_CLAIM_PARSER_VERSION = "phase3a_player_v1"
PLAYER_KNOWLEDGE_SEED_VERSION = "phase3b_player_seed_v1"
EMPIRICAL_KNOWLEDGE_SEED_VERSION = "forensic_2026_12_05_v1"
EMPIRICAL_OBSERVATION_PARSER_VERSION = "phase4e_empirical_v1"
EXPERIMENTAL_OBSERVATION_PARSER_VERSION = "phase4e_experimental_v1"
CARTOBOT_KNOWLEDGE_SEED_VERSION = "cartobot_assimilated_v1"
CARTOBOT_KNOWLEDGE_PARSER_VERSION = "cartobot_transfer_v1"
HELP_EXTRACTION_CHECKPOINT_KV = "knowledge_help_extraction_checkpoints"

ALLOWED_SOURCE_TYPES = frozenset({"help", "player", "empirical", "experimental"})
ALLOWED_KNOWLEDGE_ORIGINS = frozenset(
    {
        "cartobot_tested",
        "documented",
        "inferred",
        "unverified",
        "local_empirical",
        "local_experimental",
        "help_file",
    }
)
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

    unboxed_plain = normalize_boxed_help_text(body_plain) or body_plain
    domain = _infer_help_domain(primary_kw, unboxed_plain)

    claims: list[dict[str, Any]] = []
    unparsed: list[dict[str, Any]] = []
    prose_lines: list[str] = []
    seen_claim_keys: set[str] = set()

    def _add_claim(c: dict[str, Any]) -> None:
        if c["claim_key"] not in seen_claim_keys:
            seen_claim_keys.add(c["claim_key"])
            claims.append(c)

    raw_lines = unboxed_plain.splitlines()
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

        # 6) Explicit immunity / resistance / vulnerability / regen / repair / flee mechanic assertion
        if not extracted_from_seg and re.search(
            r"\b(?:immune|immunity|resist(?:s|ant|ance)?|vulnerable|vulnerability|regenerate|regeneration|repair(?:s|ed)?|wimpy|corpse|recall|sacrifices?)\b",
            seg_low,
        ):
            m_imm = re.search(
                r"\b(?:immune|immunity)\s+to\s+([a-z0-9' -]{2,40})",
                seg_low,
            )
            m_res = re.search(
                r"\bresist(?:s|ant|ance)?\s+(?:to\s+)?([a-z0-9' -]{2,40})",
                seg_low,
            )
            eff_extra: dict[str, Any] = {"summary": seg}
            pred_mech = "mechanic_assertion"
            if m_imm:
                eff_extra["immune_to"] = m_imm.group(1).strip(" .,;:")
                pred_mech = "action_immunity"
            elif m_res:
                eff_extra["resistant_to"] = m_res.group(1).strip(" .,;:")
                pred_mech = "action_immunity"
            _add_claim(
                _make_claim_dict(
                    domain=domain,
                    subject=subject,
                    predicate=pred_mech,
                    claim_summary=seg,
                    source_type="help",
                    source_table="help_topics",
                    source_topic=primary_kw,
                    source_entity=subject,
                    source_text=seg,
                    source_doc_hash=doc_hash,
                    parser_version=parser_version,
                    conditions=conds,
                    effects=eff_extra,
                    is_ambiguous=seg_amb,
                    ambiguity_reason=seg_amb_reason,
                )
            )
            extracted_from_seg = True

        # 7) Explicit effect / warning statement when mechanical action verb + clear assertion (conservatively flagged if ambiguous)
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

    def extract_from_all_help_topics(
        self,
        *,
        max_topics: Optional[int] = None,
        force: bool = False,
        incremental: bool = True,
    ) -> dict[str, Any]:
        """Conservatively and incrementally extract claims from stored help_topics rows with checkpoints.

        Topics whose normalized body hash and parser_version match the persisted checkpoint
        are skipped without re-parsing so restarts resume pending work without repeating completed work.
        """
        topics = self.db.get_all_help_topics_with_body()
        total_row = self.db.conn.execute("SELECT COUNT(*) AS c FROM help_topics").fetchone()
        topics_total = int(total_row["c"]) if total_row else 0

        raw_cp = self.db.get_kv(HELP_EXTRACTION_CHECKPOINT_KV, {})
        checkpoints: dict[str, dict[str, Any]] = (
            dict(raw_cp) if isinstance(raw_cp, dict) else {}
        )
        cp_dirty = False
        now_f = self._now_epoch()

        summary: dict[str, Any] = {
            "help_topics_total": topics_total,
            "help_topics_with_body": len(topics),
            "topics_processed": 0,
            "topics_skipped_unchanged": 0,
            "remaining_topics": 0,
            "claims_extracted": 0,
            "claims_created": 0,
            "claims_duplicate": 0,
            "claims_unchanged": 0,
            "ambiguous_claims": 0,
            "conflicts_linked": 0,
            "unparsed_segments_saved": 0,
        }

        limit = max(1, int(max_topics)) if max_topics is not None else None
        pending_after_limit = 0

        for topic in topics:
            primary_kw = str(topic.get("primary_keyword") or "").strip()
            body_raw = str(topic.get("body_plain") or topic.get("body_raw_ansi") or "")
            body_plain = strip_ansi(body_raw).strip()
            doc_hash = sha256_text(body_plain) if body_plain else ""
            cp_entry = checkpoints.get(primary_kw.upper()) if primary_kw else None

            if (
                incremental
                and not force
                and primary_kw
                and doc_hash
                and isinstance(cp_entry, dict)
                and cp_entry.get("doc_hash") == doc_hash
                and cp_entry.get("parser_version") == self.parser_version
            ):
                summary["topics_skipped_unchanged"] += 1
                summary["claims_unchanged"] += int(cp_entry.get("claim_count") or 0)
                continue

            if limit is not None and summary["topics_processed"] >= limit:
                pending_after_limit += 1
                continue

            r = self.extract_help_topic(topic)
            summary["topics_processed"] += 1
            summary["claims_extracted"] += r["claims_extracted"]
            summary["claims_created"] += r["claims_created"]
            summary["claims_duplicate"] += r["claims_duplicate"]
            summary["claims_unchanged"] += r["claims_unchanged"]
            summary["ambiguous_claims"] += r["ambiguous_claims"]
            summary["conflicts_linked"] += r["conflicts_linked"]
            summary["unparsed_segments_saved"] += r["unparsed_segments_saved"]

            if primary_kw and r.get("source_doc_hash"):
                checkpoints[primary_kw.upper()] = {
                    "doc_hash": r["source_doc_hash"],
                    "parser_version": self.parser_version,
                    "claim_count": int(r["claims_extracted"]),
                    "updated_at_utc": now_f,
                }
                cp_dirty = True
                if summary["topics_processed"] % 25 == 0:
                    self.db.set_kv(HELP_EXTRACTION_CHECKPOINT_KV, checkpoints)
                    cp_dirty = False

        if cp_dirty:
            self.db.set_kv(HELP_EXTRACTION_CHECKPOINT_KV, checkpoints)
        summary["remaining_topics"] = pending_after_limit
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

    def seed_empirical_knowledge(
        self,
        *,
        observed_at_utc: Optional[float] = None,
    ) -> dict[str, Any]:
        """Idempotently seed empirical game mechanics verified from live logs."""
        return seed_empirical_log_knowledge(
            self,
            observed_at_utc=observed_at_utc,
        )

    def seed_cartobot_knowledge(
        self,
        *,
        observed_at_utc: Optional[float] = None,
    ) -> dict[str, Any]:
        """Idempotently seed Cartobot knowledge with explicit origin provenance."""
        return seed_cartobot_knowledge(
            self,
            observed_at_utc=observed_at_utc,
        )

    def get_claims_by_knowledge_origin(
        self,
        origin: Optional[str] = None,
        *,
        limit: int = 500,
    ) -> list[dict[str, Any]]:
        """Query claims filtered by metadata['knowledge_origin'] (cartobot_tested/documented/inferred/unverified)."""
        claims = self.db.query_knowledge_claims(
            include_inactive=False,
            include_evidence=False,
            limit=max(1, int(limit)),
        )
        if not origin:
            return claims
        want = origin.strip().lower()
        return [
            c for c in claims
            if str((c.get("metadata") or {}).get("knowledge_origin") or "").strip().lower() == want
        ]

    def import_cartobot_bundle(
        self,
        *,
        bundle_path: Optional[str | Path] = None,
        observed_at_utc: Optional[float] = None,
    ) -> dict[str, Any]:
        """Parse the Cartobot source bundle and idempotently persist extracted knowledge claims."""
        from dod_bot_pkg.cartobot_importer import import_cartobot_bundle as _import_bundle

        return _import_bundle(
            self,
            bundle_path=bundle_path,
            observed_at_utc=observed_at_utc,
        )

    def query_imported_cartobot_knowledge(
        self,
        *,
        category: Optional[str] = None,
        origin: Optional[str] = None,
        vnum: Optional[int] = None,
        limit: int = 500,
    ) -> list[dict[str, Any]]:
        """Query persisted Cartobot source-bundle claims by category, provenance origin, or vnum."""
        return query_imported_cartobot_knowledge(
            self,
            category=category,
            origin=origin,
            vnum=vnum,
            limit=limit,
        )

    def get_cartobot_import_summary(self) -> dict[str, Any]:
        """Return persisted summary of Cartobot source-bundle claims and import ledger."""
        return get_cartobot_import_summary(self)

    def import_egg_file(
        self,
        *,
        egg_path: Optional[str | Path] = None,
        observed_at_utc: Optional[float] = None,
        run_indexers: bool = True,
        world_intel: Optional[Any] = None,
    ) -> dict[str, Any]:
        """Import ``egg.txt`` diagnostics, hlist, and help entries into DB & extractors."""
        from dod_bot_pkg.egg_importer import import_egg_knowledge as _import_egg

        return _import_egg(
            self,
            egg_path=egg_path,
            observed_at_utc=observed_at_utc,
            run_indexers=run_indexers,
            world_intel=world_intel,
        )

    # ------------------------------------------------------------------
    # Empirical & Experimental Feedback, Contradictions & Live Guidance
    # ------------------------------------------------------------------
    @staticmethod
    def _clean_mob_subject(mob_name: str) -> str:
        plain = strip_ansi(str(mob_name or "")).strip()
        return normalize_subject(plain)

    def _find_mutable_claim(
        self,
        *,
        domain: str,
        subject: str,
        predicate: str,
        source_type: str,
        condition_key: Optional[str] = None,
        condition_value: Optional[str] = None,
    ) -> Optional[dict[str, Any]]:
        rows = self.db.query_knowledge_claims(
            subject=subject,
            domain=domain,
            predicate=predicate,
            source_type=source_type,
            include_inactive=False,
            include_evidence=False,
            limit=50,
        )
        if condition_key is None:
            return rows[0] if rows else None
        target_val = str(condition_value or "").strip().lower()
        for r in rows:
            cond = r.get("conditions") or {}
            if str(cond.get(condition_key) or "").strip().lower() == target_val:
                return r
        return None

    def record_empirical_observation(
        self,
        source_text: str,
        *,
        subject: str,
        domain: str,
        predicate: str,
        effects: Optional[dict[str, Any]] = None,
        conditions: Optional[dict[str, Any]] = None,
        costs: Optional[dict[str, Any]] = None,
        restrictions: Optional[dict[str, Any]] = None,
        supports_claim: bool = True,
        corroborate_on_create: bool = False,
        source_entity: Optional[str] = None,
        source_topic: Optional[str] = None,
        details: Optional[dict[str, Any]] = None,
        observed_at_utc: Optional[float] = None,
        condition_match_key: Optional[str] = None,
    ) -> dict[str, Any]:
        """Store or update an empirical observation claim and corroborate/refute existing peers."""
        clean_subj = str(subject or "").strip() or "unknown"
        norm_subj = normalize_subject(clean_subj)
        clean_dom = (domain or "general").strip().lower()
        clean_pred = (predicate or "mechanic_assertion").strip().lower()
        norm_cond, scalar = normalize_conditions(conditions)
        now_f = self._now_epoch(observed_at_utc)

        existing = self._find_mutable_claim(
            domain=clean_dom,
            subject=clean_subj,
            predicate=clean_pred,
            source_type="empirical",
            condition_key=condition_match_key,
            condition_value=(
                str(norm_cond.get(condition_match_key) or "")
                if condition_match_key
                else None
            ),
        )
        if existing is None:
            ckey, slot, asig = build_claim_identity(
                domain=clean_dom,
                subject=clean_subj,
                predicate=clean_pred,
                claim_summary=source_text,
                conditions=norm_cond,
                costs=costs,
                effects=effects,
                restrictions=restrictions,
                applicable_min_level=scalar["applicable_min_level"],
                applicable_max_level=scalar["applicable_max_level"],
            )
            claim = self.db.upsert_knowledge_claim(
                claim_key=ckey,
                conflict_slot_key=slot,
                assertion_sig=asig,
                domain=clean_dom,
                subject=clean_subj,
                norm_subject=norm_subj,
                predicate=clean_pred,
                claim_summary=source_text,
                source_type="empirical",
                source_table="runtime_observations",
                source_topic=source_topic or clean_subj,
                source_entity=source_entity or clean_subj,
                source_text=source_text,
                source_text_hash=sha256_text(source_text),
                parser_version=EMPIRICAL_OBSERVATION_PARSER_VERSION,
                applicable_class=scalar["applicable_class"],
                applicable_race=scalar["applicable_race"],
                applicable_alignment=scalar["applicable_alignment"],
                applicable_min_level=scalar["applicable_min_level"],
                applicable_max_level=scalar["applicable_max_level"],
                applicable_context=scalar["applicable_context"],
                conditions=norm_cond,
                costs=costs or {},
                effects=effects or {},
                restrictions=restrictions or {},
                is_ambiguous=False,
                observed_at_utc=now_f,
                supersede_same_topic_revisions=False,
            )
            if corroborate_on_create and supports_claim:
                claim = self.record_corroboration(
                    int(claim["id"]),
                    source_text=source_text,
                    source_type="empirical",
                    source_entity=source_entity or clean_subj,
                    conditions=norm_cond,
                    details=details,
                    observed_at_utc=now_f,
                )
        else:
            cid = int(existing["id"])
            merged_effects = {**(existing.get("effects") or {}), **(effects or {})}
            ckey, slot, asig = build_claim_identity(
                domain=clean_dom,
                subject=clean_subj,
                predicate=clean_pred,
                claim_summary=source_text,
                conditions=norm_cond or (existing.get("conditions") or {}),
                costs=costs or (existing.get("costs") or {}),
                effects=merged_effects,
                restrictions=restrictions or (existing.get("restrictions") or {}),
                applicable_min_level=scalar["applicable_min_level"],
                applicable_max_level=scalar["applicable_max_level"],
            )
            self.db.update_knowledge_claim(
                cid,
                source_text=source_text,
                source_text_hash=sha256_text(source_text),
                claim_summary=source_text,
                claim_key=ckey,
                conflict_slot_key=slot,
                assertion_sig=asig,
                parser_version=EMPIRICAL_OBSERVATION_PARSER_VERSION,
                conditions=norm_cond or existing.get("conditions"),
                costs=costs if costs is not None else existing.get("costs"),
                effects=merged_effects,
                restrictions=restrictions if restrictions is not None else existing.get("restrictions"),
                update_reason="empirical_observation_update",
                observed_at_utc=now_f,
            )
            if supports_claim:
                claim = self.record_corroboration(
                    cid,
                    source_text=source_text,
                    source_type="empirical",
                    source_entity=source_entity or clean_subj,
                    conditions=norm_cond,
                    details=details,
                    observed_at_utc=now_f,
                )
            else:
                claim = self.record_refutation(
                    cid,
                    source_text=source_text,
                    source_type="empirical",
                    source_entity=source_entity or clean_subj,
                    conditions=norm_cond,
                    details=details,
                    observed_at_utc=now_f,
                )

        # Link and reconcile conflicting claims on the same subject
        self._link_conflicts_for_claim(claim, observed_at_utc=now_f)
        for peer in self.db.query_knowledge_claims(
            subject=norm_subj,
            include_inactive=False,
            include_evidence=False,
            limit=100,
        ):
            pid = int(peer["id"])
            if pid == int(claim["id"]) or peer.get("source_type") == "empirical":
                continue
            reason = detect_claim_conflict(claim, peer)
            if reason is not None:
                self.db.link_conflicting_knowledge_claims(
                    int(claim["id"]), pid, reason=reason, observed_at_utc=now_f
                )
                self.record_refutation(
                    pid,
                    source_text=f"Empirical contradiction ({reason}): {source_text}",
                    source_type="empirical",
                    source_entity=source_entity or clean_subj,
                    details=details,
                    observed_at_utc=now_f,
                )
        refreshed = self.get_claim(int(claim["id"]), include_evidence=True)
        return refreshed or claim

    def record_mob_encounter_observation(
        self,
        mob_name: str,
        outcome: str,
        *,
        max_burst: Optional[int] = None,
        avg_dpr: Optional[float] = None,
        xp_gained: Optional[int] = None,
        consider_text: Optional[str] = None,
        player_level: Optional[int] = None,
        player_max_hp: Optional[int] = None,
        gear_score: Optional[float] = None,
        duration_sec: Optional[float] = None,
        room_key: Optional[str] = None,
        area: Optional[str] = None,
        observed_at_utc: Optional[float] = None,
    ) -> Optional[dict[str, Any]]:
        """Persist empirical combat encounter telemetry into KnowledgeManager and flag contradictions."""
        clean_mob = strip_ansi(str(mob_name or "")).strip()
        if not clean_mob or clean_mob.lower() in ("unknown mob", "mob", "unknown"):
            return None
        norm_mob = normalize_subject(clean_mob)
        res_low = str(outcome or "unknown").strip().lower()
        now_f = self._now_epoch(observed_at_utc)

        existing = self._find_mutable_claim(
            domain="combat_encounter",
            subject=clean_mob,
            predicate="encounter_danger",
            source_type="empirical",
        )
        prev_eff = dict((existing.get("effects") or {}) if existing else {})
        samples = int(prev_eff.get("samples") or 0) + 1
        victories = int(prev_eff.get("victories") or 0) + (1 if res_low == "victory" else 0)
        flees = int(prev_eff.get("flees") or 0) + (1 if res_low in ("flee", "fled", "recalled") else 0)
        deaths = int(prev_eff.get("deaths") or 0) + (1 if res_low == "death" else 0)

        burst_pct = 0.0
        if max_burst is not None and player_max_hp and int(player_max_hp) > 0:
            burst_pct = float(max_burst) / float(player_max_hp)
        max_burst_pct = max(float(prev_eff.get("max_burst_pct") or 0.0), round(burst_pct, 4))
        max_burst_seen = max(int(prev_eff.get("max_burst") or 0), int(max_burst or 0))
        prev_dpr = float(prev_eff.get("avg_dpr") or 0.0)
        eff_dpr = (
            round(((prev_dpr * (samples - 1)) + float(avg_dpr)) / float(samples), 3)
            if avg_dpr is not None
            else prev_dpr
        )

        # Empirical danger determination: death OR >=2 flees OR repeated high burst (>=45% max HP)
        empirical_dangerous = bool(
            deaths > 0
            or flees >= 2
            or (burst_pct >= 0.45 and res_low in ("flee", "fled", "recalled", "death"))
            or (max_burst_pct >= 0.50 and samples >= 2 and victories < samples)
        )
        if victories > 0 and deaths == 0 and flees == 0 and max_burst_pct < 0.35:
            empirical_dangerous = False

        summary_txt = (
            f"Empirical combat vs {clean_mob}: outcome={res_low}, "
            f"samples={samples}, victories={victories}, flees={flees}, deaths={deaths}, "
            f"max_burst={max_burst_seen} ({round(max_burst_pct * 100.0, 1)}% HP)"
        )
        effects_payload = {
            "samples": samples,
            "victories": victories,
            "flees": flees,
            "deaths": deaths,
            "max_burst": max_burst_seen,
            "max_burst_pct": max_burst_pct,
            "avg_dpr": eff_dpr,
            "last_xp_gained": xp_gained,
            "last_player_level": player_level,
            "last_gear_score": gear_score,
            "last_duration_sec": duration_sec,
            "last_room_key": room_key,
            "last_area": area,
            "recommended_avoid": empirical_dangerous,
            "danger_tier": "dangerous" if empirical_dangerous else "safe",
        }
        if consider_text:
            effects_payload["last_consider_text"] = str(consider_text).strip()

        # Corroborate immediately when lethal/flee hazard is confirmed OR on 2nd+ sample
        corroborate_now = empirical_dangerous or (samples >= 2)
        claim = self.record_empirical_observation(
            summary_txt,
            subject=clean_mob,
            domain="combat_encounter",
            predicate="encounter_danger",
            effects=effects_payload,
            corroborate_on_create=(existing is None and empirical_dangerous),
            source_entity=clean_mob,
            details={"outcome": res_low, "burst_pct": burst_pct, "consider_text": consider_text},
            observed_at_utc=now_f,
        )
        if existing is None and corroborate_now and int(claim.get("corroboration_count") or 0) == 0:
            claim = self.record_corroboration(
                int(claim["id"]),
                source_text=summary_txt,
                source_type="empirical",
                source_entity=clean_mob,
                details=effects_payload,
                observed_at_utc=now_f,
            )

        # Detect optimistic consider/player/help claims contradicted by lethal or fleeing empirical reality
        optimistic_tokens = (
            "easy match",
            "no match for you",
            "fair match",
            "perfect match",
            "safe",
            "harmless",
            "trivial",
            "worthless",
        )
        consider_low = str(consider_text or "").strip().lower()
        if empirical_dangerous:
            for peer in self.db.query_knowledge_claims(
                subject=norm_mob,
                include_inactive=False,
                include_evidence=False,
                limit=100,
            ):
                pid = int(peer["id"])
                if pid == int(claim["id"]) or peer.get("source_type") == "empirical":
                    continue
                ptext = (
                    f"{peer.get('claim_summary') or ''} {peer.get('source_text') or ''}"
                ).lower()
                peer_eff = peer.get("effects") or {}
                claims_safe = bool(
                    peer_eff.get("safe") is True
                    or peer_eff.get("recommended_avoid") is False
                    or any(tok in ptext for tok in optimistic_tokens)
                )
                if claims_safe:
                    self.db.link_conflicting_knowledge_claims(
                        int(claim["id"]),
                        pid,
                        reason="empirical_encounter_contradicts_safety_claim",
                        observed_at_utc=now_f,
                    )
                    self.record_refutation(
                        pid,
                        source_text=summary_txt,
                        source_type="empirical",
                        source_entity=clean_mob,
                        details=effects_payload,
                        observed_at_utc=now_f,
                    )

            if consider_low and any(tok in consider_low for tok in optimistic_tokens):
                # Record the misleading consider reading explicitly as refuted claim so contradiction history is preserved
                c_key, c_slot, c_sig = build_claim_identity(
                    domain="combat_encounter",
                    subject=clean_mob,
                    predicate="consider_assessment",
                    claim_summary=f"Consider: {consider_text}",
                    effects={"safe": True, "consider_text": consider_text},
                )
                misleading = self.db.upsert_knowledge_claim(
                    claim_key=c_key,
                    conflict_slot_key=c_slot,
                    assertion_sig=c_sig,
                    domain="combat_encounter",
                    subject=clean_mob,
                    norm_subject=norm_mob,
                    predicate="consider_assessment",
                    claim_summary=f"Consider assessment claimed {clean_mob} safe: {consider_text}",
                    source_type="help",
                    source_table="consider_output",
                    source_topic=clean_mob,
                    source_entity=clean_mob,
                    source_text=str(consider_text).strip(),
                    source_text_hash=sha256_text(str(consider_text).strip()),
                    parser_version=EMPIRICAL_OBSERVATION_PARSER_VERSION,
                    effects={"safe": True, "consider_text": consider_text},
                    is_ambiguous=False,
                    observed_at_utc=now_f,
                    supersede_same_topic_revisions=False,
                )
                self.db.link_conflicting_knowledge_claims(
                    int(claim["id"]),
                    int(misleading["id"]),
                    reason="consider_safety_contradicted_by_combat_outcome",
                    observed_at_utc=now_f,
                )
                self.record_refutation(
                    int(misleading["id"]),
                    source_text=summary_txt,
                    source_type="empirical",
                    source_entity=clean_mob,
                    details=effects_payload,
                    observed_at_utc=now_f,
                )

        return self.get_claim(int(claim["id"]), include_evidence=True)

    def record_spell_or_skill_observation(
        self,
        mob_name: str,
        action_name: str,
        effect_outcome: str,
        *,
        raw_line: str = "",
        observed_at_utc: Optional[float] = None,
    ) -> Optional[dict[str, Any]]:
        """Record observed immunity, resistance, or effectiveness of a spell/skill against a mob."""
        clean_mob = strip_ansi(str(mob_name or "")).strip()
        act_low = re.sub(r"\s+", " ", strip_ansi(str(action_name or "")).strip().lower())
        eff_low = str(effect_outcome or "").strip().lower()
        if not clean_mob or not act_low:
            return None

        now_f = self._now_epoch(observed_at_utc)
        norm_mob = normalize_subject(clean_mob)
        is_immune = eff_low in ("immune", "unaffected", "no_effect")
        is_resistant = eff_low in ("resistant", "resist", "partial")
        status_label = "immune" if is_immune else ("resistant" if is_resistant else "effective")

        summary_txt = f"{clean_mob} is {status_label} to {act_low}"
        if raw_line:
            summary_txt = f"{summary_txt} ({strip_ansi(raw_line).strip()})"

        claim = self.record_empirical_observation(
            summary_txt,
            subject=clean_mob,
            domain="combat_mechanic",
            predicate="action_immunity",
            conditions={"action": act_low},
            effects={
                "action": act_low,
                "effect_outcome": eff_low,
                "immune": is_immune,
                "resistant": is_resistant,
                "effective": (not is_immune and not is_resistant),
            },
            corroborate_on_create=is_immune,
            source_entity=clean_mob,
            details={"raw_line": raw_line, "action": act_low, "effect_outcome": eff_low},
            observed_at_utc=now_f,
            condition_match_key="action",
        )

        # Check contradicting help/player claims on the action itself (e.g., "always affects all targets")
        if is_immune or is_resistant:
            for peer in self.db.query_knowledge_claims(
                subject=act_low,
                include_inactive=False,
                include_evidence=False,
                limit=50,
            ):
                if peer.get("source_type") in ("help", "player"):
                    ptxt = f"{peer.get('claim_summary') or ''} {peer.get('source_text') or ''}".lower()
                    if any(w in ptxt for w in ("always hits", "all mobs", "never fails", "ignores immunity")):
                        self.db.link_conflicting_knowledge_claims(
                            int(claim["id"]),
                            int(peer["id"]),
                            reason=f"empirical_mob_{status_label}_contradicts_unconditional_claim",
                            observed_at_utc=now_f,
                        )
                        self.record_refutation(
                            int(peer["id"]),
                            source_text=summary_txt,
                            source_type="empirical",
                            source_entity=clean_mob,
                            observed_at_utc=now_f,
                        )
        return claim

    def record_experiment_finding(
        self,
        *,
        domain: str,
        scope: str,
        hypothesis: str,
        param_key: str,
        old_value: Any,
        new_value: Any,
        kept: bool,
        baseline_metric: float,
        trial_metric: float,
        trial_samples: int,
        replications: int,
        min_replications: int = 2,
        observed_at_utc: Optional[float] = None,
    ) -> dict[str, Any]:
        """Persist replicated controlled experiment conclusions into KnowledgeManager."""
        now_f = self._now_epoch(observed_at_utc)
        dom_clean = (domain or "experiment").strip().lower()
        subj = f"{param_key}:{scope}".strip().lower()
        pred = f"experiment:{hypothesis.strip().lower()}"
        replicated = bool(kept and int(replications) >= max(1, int(min_replications)))
        verdict = "established" if replicated else ("pending_replication" if kept else "reverted")
        summary_txt = (
            f"Experiment {hypothesis} ({dom_clean}/{scope}): {param_key}={new_value} vs {old_value} "
            f"[{verdict}, reps={replications}/{min_replications}, "
            f"metric={trial_metric:.2f} vs base={baseline_metric:.2f}, samples={trial_samples}]"
        )
        effects_payload = {
            "domain": dom_clean,
            "scope": scope,
            "hypothesis": hypothesis,
            "param_key": param_key,
            "old_value": old_value,
            "new_value": new_value,
            "kept": bool(kept),
            "replicated": replicated,
            "replications": int(replications),
            "min_replications": int(min_replications),
            "baseline_metric": float(baseline_metric),
            "trial_metric": float(trial_metric),
            "trial_samples": int(trial_samples),
        }

        existing = self._find_mutable_claim(
            domain=dom_clean,
            subject=subj,
            predicate=pred,
            source_type="experimental",
        )
        if existing is None:
            ckey, slot, asig = build_claim_identity(
                domain=dom_clean,
                subject=subj,
                predicate=pred,
                claim_summary=summary_txt,
                effects=effects_payload,
            )
            claim = self.db.upsert_knowledge_claim(
                claim_key=ckey,
                conflict_slot_key=slot,
                assertion_sig=asig,
                domain=dom_clean,
                subject=subj,
                norm_subject=normalize_subject(subj),
                predicate=pred,
                claim_summary=summary_txt,
                source_type="experimental",
                source_table="strategy_experiments",
                source_topic=hypothesis,
                source_entity=scope,
                source_text=summary_txt,
                source_text_hash=sha256_text(summary_txt),
                parser_version=EXPERIMENTAL_OBSERVATION_PARSER_VERSION,
                effects=effects_payload,
                is_ambiguous=not (replicated or (not kept)),
                ambiguity_reason=None if (replicated or not kept) else "awaiting_replication_threshold",
                observed_at_utc=now_f,
                supersede_same_topic_revisions=False,
            )
        else:
            cid = int(existing["id"])
            ckey, slot, asig = build_claim_identity(
                domain=dom_clean,
                subject=subj,
                predicate=pred,
                claim_summary=summary_txt,
                effects=effects_payload,
            )
            claim = self.db.update_knowledge_claim(
                cid,
                source_text=summary_txt,
                source_text_hash=sha256_text(summary_txt),
                claim_summary=summary_txt,
                claim_key=ckey,
                conflict_slot_key=slot,
                assertion_sig=asig,
                parser_version=EXPERIMENTAL_OBSERVATION_PARSER_VERSION,
                effects=effects_payload,
                is_ambiguous=not (replicated or (not kept)),
                ambiguity_reason=None if (replicated or not kept) else "awaiting_replication_threshold",
                update_reason=f"experiment_{verdict}",
                observed_at_utc=now_f,
            )

        cid = int(claim["id"])
        if kept and replicated:
            # Corroborate established replicated experiment
            claim = self.record_corroboration(
                cid,
                source_text=summary_txt,
                source_type="experimental",
                source_entity=scope,
                details=effects_payload,
                observed_at_utc=now_f,
            )
        elif not kept:
            claim = self.record_refutation(
                cid,
                source_text=summary_txt,
                source_type="experimental",
                source_entity=scope,
                details=effects_payload,
                observed_at_utc=now_f,
            )
        return claim

    def get_effective_guidance(
        self,
        subject: str,
        *,
        domain: Optional[str] = None,
        predicate: Optional[str] = None,
        class_name: Optional[str] = None,
        level: Optional[int] = None,
        min_empirical_samples: int = 2,
    ) -> dict[str, Any]:
        """Resolve actionable runtime guidance giving verified empirical/experimental evidence
        precedence over contradicted help or player claims while keeping unverified leads advisory.
        """
        norm_subj = normalize_subject(subject)
        raw_claims = self.db.query_knowledge_claims(
            subject=norm_subj,
            domain=domain,
            predicate=predicate,
            include_inactive=False,
            include_evidence=False,
            limit=200,
        )
        claims: list[dict[str, Any]] = []
        cls_low = class_name.strip().lower() if class_name else None
        for c in raw_claims:
            cond = c.get("conditions") or {}
            c_app = (c.get("applicable_class") or "").strip().lower()
            c_list = [str(x).strip().lower() for x in (cond.get("classes") or [])]
            if cls_low and (c_app or c_list):
                if c_app != cls_low and cls_low not in c_list:
                    continue
            if level is not None:
                min_l = c.get("applicable_min_level")
                max_l = c.get("applicable_max_level")
                if min_l is not None and int(level) < int(min_l):
                    continue
                if max_l is not None and int(level) > int(max_l):
                    continue
            claims.append(c)

        # Rank claims by authority: corroborated empirical > corroborated experimental > corroborated help/player
        def _rank_key(c: dict[str, Any]) -> tuple[int, float, int]:
            src = str(c.get("source_type") or "")
            st = str(c.get("verification_status") or "")
            src_score = {"empirical": 4, "experimental": 3, "help": 2, "player": 1}.get(src, 0)
            stat_score = {
                "corroborated": 4,
                "partially_supported": 2,
                "unverified": 1,
                "ambiguous": 0,
                "refuted": -3,
                "superseded": -4,
            }.get(st, 0)
            return (
                src_score * 10 + stat_score,
                float(c.get("confidence") or 0.0),
                int(c.get("corroboration_count") or 0),
            )

        established: list[dict[str, Any]] = []
        unestablished: list[dict[str, Any]] = []
        refuted: list[dict[str, Any]] = []
        immune_actions: set[str] = set()
        resistant_actions: set[str] = set()
        avoid_mob = False
        avoid_reason: Optional[str] = None
        contradictions_detected = False
        max_samples = 0

        for c in claims:
            if c.get("has_conflict"):
                contradictions_detected = True
            st = str(c.get("verification_status") or "")
            src = str(c.get("source_type") or "")
            eff = c.get("effects") or {}
            if st == "refuted":
                refuted.append(c)
                continue
            if c.get("is_ambiguous") and st not in ("corroborated",):
                unestablished.append(c)
                continue

            is_established = False
            if st == "corroborated":
                if src == "experimental":
                    reps = int(eff.get("replications") or 1)
                    min_reps = int(eff.get("min_replications") or 2)
                    is_established = bool(eff.get("replicated", reps >= min_reps))
                else:
                    is_established = True
            elif src == "empirical" and eff.get("recommended_avoid"):
                # Immediate death or repeated flee empirical evidence protects character right away
                samples = int(eff.get("samples") or 0)
                if int(eff.get("deaths") or 0) > 0 or int(eff.get("flees") or 0) >= 2 or samples >= min_empirical_samples:
                    is_established = True

            if is_established:
                established.append(c)
                max_samples = max(max_samples, int(eff.get("samples") or c.get("corroboration_count") or 1))
                if eff.get("recommended_avoid"):
                    avoid_mob = True
                    avoid_reason = (
                        f"empirical_deaths={eff.get('deaths', 0)},flees={eff.get('flees', 0)},"
                        f"burst_pct={eff.get('max_burst_pct', 0)}"
                    )
                if eff.get("immune") and eff.get("action"):
                    immune_actions.add(str(eff["action"]).strip().lower())
                if eff.get("immune_to"):
                    immune_actions.add(str(eff["immune_to"]).strip().lower())
                if eff.get("resistant") and eff.get("action"):
                    resistant_actions.add(str(eff["action"]).strip().lower())
                if eff.get("resistant_to"):
                    resistant_actions.add(str(eff["resistant_to"]).strip().lower())
            else:
                unestablished.append(c)

        established.sort(key=_rank_key, reverse=True)
        best = established[0] if established else None
        prefer_empirical = bool(
            best is not None and best.get("source_type") in ("empirical", "experimental")
            and (contradictions_detected or bool(refuted))
        )

        return {
            "subject": norm_subj,
            "avoid_mob": avoid_mob,
            "avoid_reason": avoid_reason,
            "immune_actions": sorted(immune_actions),
            "resistant_actions": sorted(resistant_actions),
            "prefer_empirical_override": prefer_empirical,
            "contradictions_detected": contradictions_detected or bool(refuted),
            "established_claims": established,
            "unestablished_leads": unestablished,
            "refuted_claims": refuted,
            "best_claim": best,
            "confidence": float(best["confidence"]) if best else 0.0,
            "sample_size": max_samples,
        }

    def query_unified_guidance(
        self,
        subject: str,
        *,
        domain: Optional[str] = None,
        entity_type: Optional[str] = None,
        category: Optional[str] = None,
        class_name: Optional[str] = None,
        level: Optional[int] = None,
        world_intel: Optional[Any] = None,
    ) -> dict[str, Any]:
        """Combine KnowledgeManager and WorldIntelligenceEngine with strict provenance hierarchy.

        Hierarchy (highest wins):
            verified_mechanic / empirical_corroborated (5)
            > live_observation (4)
            > player / player_observation (3)
            > documented / cartobot_tested (2)
            > map_inferred / inferred (1)
            > unverified / untested (0)
        """
        from dod_bot_pkg.db import WORLD_INTEL_PROVENANCE_RANK

        eff = self.get_effective_guidance(
            subject,
            domain=domain,
            class_name=class_name,
            level=level,
        )
        wi = world_intel
        if wi is None:
            from dod_bot_pkg.world_intelligence import WorldIntelligenceEngine

            wi = WorldIntelligenceEngine(self.db)

        norm_subj = normalize_subject(subject)
        entities = wi.search_entities(norm_subj, category=category, limit=25)
        relationships = wi.query_relationships(entity_name=norm_subj, entity_type=entity_type, limit=40)
        disc_guidance = wi.get_discovery_guidance(entity_type=entity_type, entity_name=norm_subj)
        contradictions = list(disc_guidance.get("open_contradictions") or [])
        contradictions.extend(
            self.db.get_knowledge_contradictions(entity_type=entity_type, entity_name=norm_subj, limit=25)
        )

        # Evaluate strict provenance tier
        tier_rank = 0
        tier_name = "unverified"
        tier_map = {
            5: "verified_mechanic",
            4: "live_observation",
            3: "player",
            2: "documented",
            1: "map_inferred",
            0: "unverified",
        }
        best_claim = eff.get("best_claim")
        if best_claim:
            src = str(best_claim.get("source_type") or "")
            st = str(best_claim.get("verification_status") or "")
            origin = str((best_claim.get("metadata") or {}).get("knowledge_origin") or "")
            if src == "empirical" and st == "corroborated":
                tier_rank = max(tier_rank, 5)
            elif src == "experimental" and st == "corroborated":
                tier_rank = max(tier_rank, 5)
            elif src == "empirical":
                tier_rank = max(tier_rank, 4)
            elif origin == "cartobot_tested" or src == "help" or origin == "documented":
                tier_rank = max(tier_rank, 2)
            elif src == "player":
                tier_rank = max(tier_rank, 3)

        for vf in disc_guidance.get("verified_facts") or []:
            if str(vf.get("status") or "") == "validated":
                tier_rank = max(tier_rank, 5)

        for ent in entities:
            prov = str(ent.get("provenance") or "documented")
            r = int(WORLD_INTEL_PROVENANCE_RANK.get(prov, 0))
            if r >= 5:
                tier_rank = max(tier_rank, 5)
            elif r == 4:
                tier_rank = max(tier_rank, 4)
            elif r == 3:
                tier_rank = max(tier_rank, 3)
            elif r == 2:
                tier_rank = max(tier_rank, 2)
            elif r == 1:
                tier_rank = max(tier_rank, 1)

        tier_name = tier_map.get(tier_rank, "unverified")

        immune_actions = set(eff.get("immune_actions") or [])
        resistant_actions = set(eff.get("resistant_actions") or [])
        vulnerable_actions: set[str] = set()
        for rel in relationships:
            rel_name = str(rel.get("relation") or "").lower()
            dst = str(rel.get("dst_name") or "").strip().lower()
            if not dst:
                continue
            if rel_name == "immune_to":
                immune_actions.add(dst)
            elif rel_name == "resistant_to":
                resistant_actions.add(dst)
            elif rel_name == "vulnerable_to":
                vulnerable_actions.add(dst)

        uncertainty_flags: list[str] = []
        if tier_rank < 4:
            uncertainty_flags.append("not_yet_live_verified")
        if eff.get("contradictions_detected") or contradictions:
            uncertainty_flags.append("open_contradictions_present")
        if eff.get("unestablished_leads") and not eff.get("established_claims"):
            uncertainty_flags.append("advisory_only_unverified_claims")

        return {
            "subject": norm_subj,
            "provenance_tier": tier_name,
            "provenance_rank": tier_rank,
            "avoid_mob": bool(eff.get("avoid_mob")),
            "avoid_reason": eff.get("avoid_reason"),
            "immune_actions": sorted(immune_actions),
            "resistant_actions": sorted(resistant_actions),
            "vulnerable_actions": sorted(vulnerable_actions),
            "uncertainty_flags": uncertainty_flags,
            "contradictions_detected": bool(eff.get("contradictions_detected") or contradictions),
            "contradictions": contradictions,
            "established_claims": eff.get("established_claims") or [],
            "advisory_leads": eff.get("unestablished_leads") or [],
            "refuted_claims": eff.get("refuted_claims") or [],
            "verified_facts": disc_guidance.get("verified_facts") or [],
            "untested_claims": disc_guidance.get("untested_claims") or [],
            "world_entities": entities,
            "relationships": relationships,
            "confidence": float(eff.get("confidence") or (entities[0].get("confidence", 0.0) if entities else 0.0)),
            "sample_size": int(eff.get("sample_size") or 0),
        }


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


EMPIRICAL_2026_12_05_SEEDS: tuple[dict[str, Any], ...] = (
    {
        "seed_key": "emp_20261205_gurg_smithy_safe_room",
        "subject": "Gurg",
        "domain": "world_entity",
        "predicate": "npc_role_and_location",
        "source_text": (
            "Gurg works in Hilorex's Smithy (#1732, Hobgoblin Keep), crafts/repairs starter gear, "
            "and emits NPC tells such as \"I make what can, so only take what need.\" which must not "
            "trigger the player-tell kill switch."
        ),
        "conditions": {"context": "hobgoblin keep"},
        "effects": {
            "room_vnum": 1732,
            "room_title": "Hilorex's Smithy",
            "area": "Hobgoblin Keep",
            "role": "blacksmith",
            "npc_tell_safe": True,
        },
        "evidence": (
            "[2026-12-05 log L660-668] Hilorex's Smithy (#1732): "
            "\"Gurg looks up from his work momentarily as Loriska enters.\" "
            "\"Gurg tells you, \\\"I make what can, so only take what need.\\\"\""
        ),
    },
    {
        "seed_key": "emp_20261205_magical_room_regen_and_fade_pull",
        "subject": "Magical Room (#1730)",
        "domain": "death_corpse",
        "predicate": "room_regen_and_fade_recovery",
        "source_text": (
            "Magical Room (#1730) in Hobgoblin Keep rapidly restores HP/mana/MV "
            "(\"The magical energies of this room are absorbed!\") and receives Loriska resting at 1 HP "
            "after lethal bleed/fade-to-black (\"...Everything begins to fade to black.\" -> "
            "\"a strong magical force pulls you into one direction\"); character must stand before moving."
        ),
        "conditions": {"context": "hobgoblin keep"},
        "effects": {
            "room_vnum": 1730,
            "room_title": "Magical Room",
            "exit_ne_to_vnum": 1716,
            "regen_absorbed_message": "The magical energies of this room are absorbed!",
            "post_fade_position": "resting",
            "requires_stand_to_move": True,
        },
        "evidence": (
            "[2026-12-05 log L1518, L3610-3634] \"The magical energies of this room are absorbed!\" "
            "and \"...Everything begins to fade to black.\" -> wakes resting in <#1730> at 1/44hp; "
            "\"ne\" -> \"Nah... You feel too relaxed...\" -> \"stand\" -> \"You gather yourself and stand up.\""
        ),
    },
    {
        "seed_key": "emp_20261205_hilorex_hideout_fire_and_food_gate",
        "subject": "Avatar of Hilorex",
        "domain": "survival",
        "predicate": "hideout_hub_mechanics",
        "source_text": (
            "Underground Hideout (#1716) contains a fountain, a magical fire, and the Avatar of Hilorex. "
            "Cooking a mob heart at the magical fire burns it into an edible burnt heart "
            "(\"catches on fire burning it to a crisp!\" -> \"eat heart\" -> \"You savagely devour a burnt heart!\"). "
            "\"say I need food\" fails when short on copper (\"don't have enough copper.\"). "
            "Hilorex casts reversed-word buffs (e.g. 'yrl' -> fly, 'nyleav', 'erahpas', 'nynredle')."
        ),
        "conditions": {"context": "underground hideout"},
        "effects": {
            "room_vnum": 1716,
            "has_fountain": True,
            "has_magical_fire": True,
            "cooks_heart_to": "burnt heart",
            "food_request_requires_copper": True,
        },
        "evidence": (
            "[2026-12-05 log L3645-3667, L9284-9295] \"say I need food\" -> "
            "\"The Avatar of Hilorex tells you, \\\"I'm sorry Loriska, but you don't have enough copper.\\\"\"; "
            "\"cook heart\" -> \"the heart of a hobgoblin catches on fire burning it to a crisp!\" -> "
            "\"eat heart\" -> \"You savagely devour a burnt heart!\""
        ),
    },
    {
        "seed_key": "emp_20261205_oleidon_single_lesson_cap",
        "subject": "Oleidon",
        "domain": "skill",
        "predicate": "trainer_lesson_cap",
        "source_text": (
            "Oleidon, the skills master in Training Room (#1729), grants a single initial practice session "
            "per unlocked ability (raising 0% to ~15-20%) and immediately warns \"You'll have to practice it "
            "on your own now...\"; further practice attempts return \"I've taught you everything I can about <skill>.\" "
            "without increasing percentage. Additional proficiency comes only from live ability use."
        ),
        "conditions": {"context": "training room"},
        "effects": {
            "room_vnum": 1729,
            "one_lesson_per_skill": True,
            "further_gain_method": "ability_use",
        },
        "restrictions": {
            "repeat_trainer_practice_blocked": True,
        },
        "evidence": (
            "[2026-12-05 log L4953-4966] \"prac cure light\" -> \"You practice cure light.\" + "
            "\"Oleidon, the skills master tells you. 'You'll have to practice it on your own now...'\"; "
            "\"prac warmup\" -> \"Oleidon, the skills master tells you, 'I've taught you everything I can about warmup.'\""
        ),
    },
    {
        "seed_key": "emp_20261205_study_ankheg_ambush",
        "subject": "ankheg",
        "domain": "combat_encounter",
        "predicate": "ambush_room_hazard",
        "source_text": (
            "Entering Study (#1697, Hobgoblin Keep) can trigger a burrowing ambush "
            "(\"An ankheg breaks through the floor!\") that immediately initiates dangerous high-damage combat "
            "(_traumatizes_ / _devastates_)."
        ),
        "conditions": {"context": "hobgoblin keep"},
        "effects": {
            "room_vnum": 1697,
            "room_title": "Study",
            "ambush_message": "An ankheg breaks through the floor!",
            "recommended_avoid": True,
            "danger_tier": "dangerous",
        },
        "evidence": (
            "[2026-12-05 log L3195-3235] Study (#1697): "
            "\"An ankheg breaks through the floor!\" -> \"an ankheg _traumatizes_ you!\" / \"an ankheg _devastates_ you!\""
        ),
    },
    {
        "seed_key": "emp_20261205_fighting_style_spellcasting_gate",
        "subject": "evasive style",
        "domain": "combat_mechanic",
        "predicate": "style_spellcasting_requirement",
        "source_text": (
            "Standard fighting style (Style:S) blocks combat spellcasting with "
            "\"This fighting style is too demanding for that!\"; Cleric offensive/healing casts in combat "
            "require switching to evasive style (\"style evasive\" -> Style:E). "
            "Style switching in combat can fail transiently with \"You nearly trip in a lame attempt to adopt an evasive fighting style.\""
        ),
        "conditions": {"class_name": "Cleric"},
        "effects": {
            "requires_style": "evasive",
            "prompt_style_code": "E",
            "blocked_in_styles": ["standard"],
            "transient_trip_retryable": True,
        },
        "evidence": (
            "[2026-12-05 log L908, L1373, L3437] \"This fighting style is too demanding for that!\" "
            "under Style:S; \"You nearly trip in a lame attempt to adopt an evasive fighting style.\" under Style:E transition."
        ),
    },
    {
        "seed_key": "emp_20261205_stun_incapacitation_thresholds",
        "subject": "incapacitation",
        "domain": "combat_mechanic",
        "predicate": "hp_state_thresholds",
        "source_text": (
            "At 0 HP character actions fail with \"You are too stunned to do that.\"; "
            "at negative HP (e.g. -4/56hp to -10/56hp) character is incapacitated/bleeding and commands fail with "
            "\"You are hurt far too bad for that.\" and \"You wish that your wounds would stop BLEEDING so much!\""
        ),
        "effects": {
            "stun_hp": 0,
            "stun_message": "You are too stunned to do that.",
            "incap_hp_max": -1,
            "incap_message": "You are hurt far too bad for that.",
            "negative_hp_possible": True,
        },
        "evidence": (
            "[2026-12-05 log L2436, L2570, L3601] \"You are hurt far too bad for that.\", "
            "\"You are too stunned to do that.\", prompt \"[BOT|-10/56hp ...]\""
        ),
    },
    {
        "seed_key": "emp_20261205_warmup_buff_lifecycle",
        "subject": "warmup",
        "domain": "skill",
        "predicate": "buff_lifecycle",
        "source_text": (
            "\"warmup\" may fail transiently with \"You launch yourself into a series of warm-up exercises "
            "but you develop cramps in your side.\" and succeed with \"You launch yourself into a series of "
            "rigorous warm-up exercises.\", adding \"Affected: warmup\" (+max HP while active) until \"Your muscles have cooled down\"."
        ),
        "effects": {
            "affect_name": "warmup",
            "fail_phrase": "develop cramps in your side",
            "success_phrase": "series of rigorous warm-up exercises",
            "expiry_phrase": "Your muscles have cooled down",
        },
        "evidence": (
            "[2026-12-05 log L4968-4996, L5333] cramps failure x4 -> rigorous success -> Affected: warmup (56->60hp) -> \"Your muscles have cooled down\""
        ),
    },
    {
        "seed_key": "emp_20261205_golden_liquid_vial",
        "subject": "a vial filled with golden liquid",
        "domain": "consumable",
        "predicate": "quaff_effect",
        "source_text": (
            "Looted from a drunken hobgoblin; quaffing mends light wounds (+4 to +5 HP observed) "
            "and triggers a secondary armor cantrip attempt that can succeed or emit \"You failed.\""
        ),
        "effects": {
            "looted_from": "a drunken hobgoblin",
            "primary_effect": "heal_light_wounds",
            "secondary_effect": "armor_cantrip",
            "secondary_can_fail": True,
        },
        "evidence": (
            "[2026-12-05 log L7005-7021, L8173-8185] \"You quaff a vial filled with golden liquid.\" -> "
            "\"Your light wounds mend and your pain ebbs slightly.\" + armor glow (9->13hp) or \"You failed.\" (14->19hp)."
        ),
    },
)


def seed_empirical_log_knowledge(
    target: KnowledgeManager | BotDatabase,
    *,
    observed_at_utc: Optional[float] = None,
) -> dict[str, Any]:
    """Idempotently persist empirical game mechanics verified from 2026-12-05 live logs."""
    if isinstance(target, KnowledgeManager):
        km = target
    elif isinstance(target, BotDatabase):
        km = KnowledgeManager(target)
    else:
        raise TypeError(f"Expected KnowledgeManager or BotDatabase, got {type(target).__name__}")

    now_f = km._now_epoch(observed_at_utc)
    created = 0
    unchanged = 0
    claim_ids: list[int] = []
    by_seed_key: dict[str, int] = {}

    for spec in EMPIRICAL_2026_12_05_SEEDS:
        clean_subj = str(spec["subject"]).strip()
        norm_subj = normalize_subject(clean_subj)
        clean_dom = str(spec["domain"]).strip().lower()
        clean_pred = str(spec["predicate"]).strip().lower()
        norm_cond, scalar = normalize_conditions(spec.get("conditions"))
        effects = dict(spec.get("effects") or {})
        restrictions = dict(spec.get("restrictions") or {})
        src_text = str(spec["source_text"]).strip()
        ev_text = str(spec["evidence"]).strip()

        ckey, slot, asig = build_claim_identity(
            domain=clean_dom,
            subject=clean_subj,
            predicate=clean_pred,
            claim_summary=src_text,
            conditions=norm_cond,
            effects=effects,
            restrictions=restrictions,
            applicable_min_level=scalar["applicable_min_level"],
            applicable_max_level=scalar["applicable_max_level"],
        )
        claim = km.db.upsert_knowledge_claim(
            claim_key=ckey,
            conflict_slot_key=slot,
            assertion_sig=asig,
            domain=clean_dom,
            subject=clean_subj,
            norm_subject=norm_subj,
            predicate=clean_pred,
            claim_summary=src_text,
            source_type="empirical",
            source_table="live_session_logs",
            source_topic="2026-12-05#19-35-30.txt",
            source_entity=clean_subj,
            source_text=src_text,
            source_text_hash=sha256_text(src_text),
            parser_version=EMPIRICAL_OBSERVATION_PARSER_VERSION,
            applicable_class=scalar["applicable_class"],
            applicable_race=scalar["applicable_race"],
            applicable_alignment=scalar["applicable_alignment"],
            applicable_min_level=scalar["applicable_min_level"],
            applicable_max_level=scalar["applicable_max_level"],
            applicable_context=scalar["applicable_context"],
            conditions=norm_cond,
            effects=effects,
            restrictions=restrictions,
            is_ambiguous=False,
            metadata={
                "seed_key": spec["seed_key"],
                "seed_version": EMPIRICAL_KNOWLEDGE_SEED_VERSION,
                "log_file": "2026-12-05#19-35-30.txt",
            },
            observed_at_utc=now_f,
            supersede_same_topic_revisions=False,
        )
        cid = int(claim["id"])
        act = claim.get("action")
        if act == "created":
            created += 1
            km.record_corroboration(
                cid,
                source_text=ev_text,
                source_type="empirical",
                source_topic="2026-12-05#19-35-30.txt",
                source_entity=clean_subj,
                conditions=norm_cond,
                details={
                    "seed_key": spec["seed_key"],
                    "seed_version": EMPIRICAL_KNOWLEDGE_SEED_VERSION,
                },
                observed_at_utc=now_f,
            )
            km._link_conflicts_for_claim(claim, observed_at_utc=now_f)
        else:
            unchanged += 1
        claim_ids.append(cid)
        by_seed_key[spec["seed_key"]] = cid

    return {
        "seed_version": EMPIRICAL_KNOWLEDGE_SEED_VERSION,
        "seed_count": len(EMPIRICAL_2026_12_05_SEEDS),
        "claims_created": created,
        "claims_unchanged": unchanged,
        "claim_ids": claim_ids,
        "by_seed_key": by_seed_key,
    }


CARTOBOT_KNOWLEDGE_SEEDS: tuple[dict[str, Any], ...] = (
    # --- Cartobot-tested Coinage, Banking, and Economy ---
    {
        "seed_key": "cb_coin_exchange_platinum_vs_local",
        "knowledge_origin": "cartobot_tested",
        "subject": "currency exchange",
        "domain": "economy",
        "predicate": "coin_conversion_scale",
        "source_text": (
            "Dawn of Demise coinage conversion reconciled from Cartobot, HELP MONEY ('5 GP = 1 PP'), and HELP EXCHANGE: "
            "1 gp = 100 cp, 1 sp = 10 cp, 1 ep = 50 cp, and 1 pp = 500 cp (5 gp)."
        ),
        "effects": {"cp": 1, "sp": 10, "ep": 50, "gp": 100, "pp": 500},
        "is_ambiguous": False,
        "evidence": "[egg.txt HELP MONEY/EXCHANGE & cartobot/dodbot.py COIN_VALUE] Verified coins: CP=1, SP=10, EP=50, GP=100, PP=500.",
    },
    {
        "seed_key": "cb_bank_balance_in_the_bank_section",
        "knowledge_origin": "cartobot_tested",
        "subject": "bank balance",
        "domain": "economy",
        "predicate": "command_output_parsing",
        "source_text": (
            "The 'gold' command prints carried purse and Total lines before 'In the bank :'; "
            "parsers must extract balances strictly after 'In the bank :' to avoid counting carried coins as banked."
        ),
        "effects": {"command": "gold", "section_marker": "In the bank :", "one_account_all_banks": True},
        "is_ambiguous": False,
        "evidence": "[cartobot/dodbot.py bank_balance] Purse + Total lines preceded 'In the bank :' causing double-count on 11-11.",
    },
    {
        "seed_key": "cb_coins_corpse_slot_overflow",
        "knowledge_origin": "cartobot_tested",
        "subject": "corpse coins",
        "domain": "death_corpse",
        "predicate": "inventory_slot_requirement",
        "source_text": (
            "Picking up coins requires an inventory slot; when all pack slots are full ('coins: you can't carry that many items'), "
            "stow scrolls, spare light, or second food (keep one food out) into bag of holding before 'get coins corpse' and 'sacrifice corpse'."
        ),
        "effects": {"requires_free_slot": True, "stow_priority": ["scrolls", "spare_light", "second_food"]},
        "is_ambiguous": False,
        "evidence": "[cartobot/dodbot.py fight_loop L2415-2436] Avoids losing corpse coins before sacrifice destroys corpse.",
    },
    # --- Cartobot-tested Area & Mob Hazards ---
    {
        "seed_key": "cb_hazard_draywin_gnoll_burst",
        "knowledge_origin": "cartobot_tested",
        "subject": "Draywin gnoll",
        "domain": "world_hazard",
        "predicate": "lethal_burst_damage",
        "source_text": "Gnolls near Draywin were observed dealing ~249 damage in opening rounds.",
        "effects": {"area": "Draywin", "observed_burst": 249, "recommended_avoid": True},
        "is_ambiguous": False,
        "evidence": "[cartobot/dodbot.py] Draywin gnoll opening burst ~249 HP.",
    },
    {
        "seed_key": "cb_hazard_magus_tower_and_scotia_perawindale",
        "knowledge_origin": "cartobot_tested",
        "subject": "Scotia grayknight and Perawindale and Magus Tower",
        "domain": "world_hazard",
        "predicate": "dangerous_areas",
        "source_text": (
            "Cartobot logs flagged Magus Tower checkpoint, Scotia's grayknight, Perawindale, "
            "Vanisias Vengeance crew (390->202 HP in 4s maul), and #249 shadow guardian as severe maul/death hazards."
        ),
        "effects": {"hazards": ["Magus Tower", "Scotia grayknight", "Perawindale", "Vanisias Vengeance crew", "#249 shadow guardian"], "recommended_avoid": True},
        "is_ambiguous": False,
        "evidence": "[cartobot/dodbot.py] Observed lethal/maul bursts forcing multi-room quarantine.",
    },
    {
        "seed_key": "cb_hazard_orborlon_cave_fisher_and_bachlanaer_rats",
        "knowledge_origin": "cartobot_tested",
        "subject": "Tunnels under Orborlon and Bachla'naer",
        "domain": "world_hazard",
        "predicate": "reopening_hazard",
        "source_text": (
            "Cave fisher in Tunnels under Orborlon (#1001/#1006/#1008/#1051) and roaming rats in Bachla'naer "
            "(#4552/#4558/#4559/#4563) caused repeated flees across level-ups, requiring large reopen margin (level + 12)."
        ),
        "effects": {"reopen_margin_on_death_or_reflee": 12, "rooms": [1001, 1006, 1008, 1051, 4552, 4558, 4559, 4563]},
        "is_ambiguous": False,
        "evidence": "[cartobot/dodbot.py L2362-2377] Two flees at L25 + third at L27 triggered MAULED_SLACK.",
    },
    {
        "seed_key": "cb_hazard_sewer_mischievous_rat_fever",
        "knowledge_origin": "cartobot_tested",
        "subject": "mischievous rat",
        "domain": "survival",
        "predicate": "coin_theft_and_sleep_fever",
        "source_text": (
            "Mischievous rats in lower sewers steal carried coins during sleep and inflict sewer fever "
            "blocking sleep until cured, healed, rested, or expired."
        ),
        "effects": {"steals_coins_while_sleeping": True, "inflicts_sleep_fever": True},
        "is_ambiguous": False,
        "evidence": "[cartobot/dodbot.py L5823] Lower sewer mischievous rats drained 2672 cp to 1201 while sleeping.",
    },
    {
        "seed_key": "cb_knat_good_prey_defender_and_bystander",
        "knowledge_origin": "cartobot_tested",
        "subject": "older lady and traveling merchant",
        "domain": "combat_mechanic",
        "predicate": "defender_and_bystander_rules",
        "source_text": (
            "In good-prey alignment rooms (#10552), finishing primary target when a strong defender joins ('older lady', ~90 dmg/rd) "
            "requires fleeing immediately once the child dies; 'traveling merchant' is a non-hostile bystander rather than active threat."
        ),
        "effects": {"defender_mob": "older lady", "harmless_bystander": "traveling merchant", "flee_immediately_after_primary": True},
        "is_ambiguous": False,
        "evidence": "[cartobot/dodbot.py L2286-2297, HARMLESS_BYSTANDER] Room #10552 observations.",
    },
    {
        "seed_key": "cb_room_name_mismatch_blackmoor_bouncer",
        "knowledge_origin": "cartobot_tested",
        "subject": "room view mismatch",
        "domain": "navigation",
        "predicate": "guard_against_bounced_room_overwrite",
        "source_text": (
            "Certain portals/bouncers (#1716 vs Blackmoor #16835) bounce movement while prompt/view may mismatch stored room title; "
            "verify room title consistency before overwriting existing exits/contents."
        ),
        "effects": {"check_title_before_overwrite": True, "observed_pair": ["#1716", "#16835"]},
        "is_ambiguous": False,
        "evidence": "[cartobot/dodbot.py] Blackmoor bouncer view mismatch.",
    },
    # --- Cartobot-tested Combat, SMAUG Internals, and Survival ---
    {
        "seed_key": "cb_smaug_pcdata_killed_xp_cap",
        "knowledge_origin": "documented",
        "subject": "xp penalty queue",
        "domain": "combat_mechanic",
        "predicate": "pcdata_killed_rotation",
        "source_text": (
            "SMAUG tracks the last N = (level + 3) * 25 / 50 distinct mob types killed (pcdata->killed) and reduces/zeroes XP for repeats; "
            "killing other mob types rotates the queue and restores full XP, unlike permanently zero-XP mobs."
        ),
        "effects": {"queue_formula": "(level+3)*25/50", "recoverable_via_variety": True},
        "is_ambiguous": False,
        "evidence": "[cartobot/dodbot.py L1849, L7789] pcdata->killed circular queue documented in SMAUG.",
    },
    {
        "seed_key": "cb_foe_nearly_dead_finish_saves_favor_xp",
        "knowledge_origin": "cartobot_tested",
        "subject": "flee vs finish",
        "domain": "combat_mechanic",
        "predicate": "foe_nearly_dead_override",
        "source_text": (
            "Fleeing reduces deity favor and costs XP per failed attempt; when foe is 'almost dead|DYING|leaking guts|covered in blood', "
            "finish the fight if a flee already failed or if HP > 1.5*round_worst and HP > 15%."
        ),
        "effects": {"patterns": ["almost dead", "DYING", "leaking guts", "covered in blood"], "finish_on_failed_flee": True},
        "is_ambiguous": False,
        "evidence": "[cartobot/dodbot.py L2321-2333] 12 failed flees vs orc captain cost ~150k XP.",
    },
    {
        "seed_key": "cb_stun_hold_and_disarm_recovery",
        "knowledge_origin": "cartobot_tested",
        "subject": "combat stun and disarm",
        "domain": "combat_mechanic",
        "predicate": "stun_hold_and_rearm",
        "source_text": (
            "Stuns keep combat danger active for 12s (STUN_HOLD) even if prompt drops combat flag; "
            "disarms drop the wielded weapon to room floor requiring immediate 'get <kw>' + 'wield <kw>'."
        ),
        "effects": {"stun_hold_sec": 12.0, "rearm_commands": ["get", "wield"]},
        "is_ambiguous": False,
        "evidence": "[cartobot/dodbot.py STUN_HOLD, L2394, L2410] #3141 stun 53->9 HP; sewer rat disarm.",
    },
    {
        "seed_key": "cb_shunned_favor_fumble_retry",
        "knowledge_origin": "cartobot_tested",
        "subject": "fumble retry",
        "domain": "survival",
        "predicate": "shunned_favor_action_retry",
        "source_text": (
            "At low/shunned deity favor, actions randomly fumble ('pick your nose instead', 'under a pile of other stuff', "
            "'beyond your grasp', 'In just a second') or trigger sudden sleep collapse ('In your dreams'); retry up to 4x after 'wake'+'stand'."
        ),
        "effects": {"max_retries": 4, "sleep_collapse_recovery": ["wake", "stand"]},
        "is_ambiguous": False,
        "evidence": "[cartobot/dodbot.py retry_fumble L4792-4808] Observed from 11-07 at favor shunned.",
    },
    {
        "seed_key": "cb_hallucination_and_mental_state_tending",
        "knowledge_origin": "cartobot_tested",
        "subject": "mental state",
        "domain": "survival",
        "predicate": "tend_mind_and_hallucination_freeze",
        "source_text": (
            "Elevated mental state ('Your mind is racing' .. 'Supreme Entity', -7 hitroll) requires filling BOTH food & water then resting in a haven; "
            "if racial trouble raises mental state at positive alignment, hunt alignment-lowering mobs instead of resting. "
            "During hallucination lines, freeze room title/exits/contents overwrites for 10 min and only soft-skip missing food for 10 min."
        ),
        "effects": {"halluc_freeze_sec": 600, "stall_backoff_after_sec": 7200, "backoff_sec": 3600, "race_trouble_hunt_align": True},
        "is_ambiguous": False,
        "evidence": "[cartobot/dodbot.py tend_mind L3002-3058, L4581-4589] Starvation hallucinations & Supreme Entity hitroll loss.",
    },
    {
        "seed_key": "cb_limbo_myrlith_and_drowning_scroll",
        "knowledge_origin": "cartobot_tested",
        "subject": "Limbo #2 and deep water drowning",
        "domain": "navigation",
        "predicate": "emergency_escape_sequence",
        "source_text": (
            "In Limbo (#2), recover with 'wake', 'stand', and 'myrlith'. When drowning or exhausted in deep water (#9743), "
            "recite a return/recall scroll before spending deity favor on 'supplicate recall'."
        ),
        "effects": {"limbo_vnum": 2, "limbo_cmd": "myrlith", "drowning_prefer_scroll_over_supplicate": True},
        "is_ambiguous": False,
        "evidence": "[cartobot/dodbot.py] Observed Limbo #2 escape & drowning #9743 recovery.",
    },
    {
        "seed_key": "cb_dark_room_blind_eat_and_light_spares",
        "knowledge_origin": "cartobot_tested",
        "subject": "light source management",
        "domain": "survival",
        "predicate": "dark_room_blind_operations",
        "source_text": (
            "Torches burn ~20m and lanterns ~30m; carry spare lanterns/lamps in bag of holding. In pitch dark, 'look in bag' shows nothing, "
            "so pull lights and eat blind by keyword ('get lantern bag', 'eat apple', 'get apple bag')."
        ),
        "effects": {"torch_min": 20, "lantern_min": 30, "default_light_spares": 4, "blind_foods_supported": True},
        "is_ambiguous": False,
        "evidence": "[cartobot/dodbot.py eat_blind L4492-4549, L7258] Pitch-black inventory/bag limitations.",
    },
    {
        "seed_key": "cb_skills_pummel_vs_kick_and_frenzy",
        "knowledge_origin": "documented",
        "subject": "pummel and kick and frenzy",
        "domain": "skill",
        "predicate": "expected_damage_and_cooldown",
        "source_text": (
            "From L30+, pummel deals flat min(level, 40) vs kick's 1..level; choose by expected damage (skill_pct * avg_dmg) "
            "giving pummel ~33% training share while catching up. Frenzy grants +5% HP/MV, +3 STR, -1 DEX for level ticks (~20m cooldown, 120s retry). "
            "Always practice equipped weapon's 'Weapon type:' skill first."
        ),
        "effects": {"pummel_min_level": 30, "pummel_cap": 40, "frenzy_cd_ok": 1200, "frenzy_cd_fail": 120},
        "is_ambiguous": False,
        "evidence": "[cartobot/dodbot.py combat_skill L4676-4696, weapon_skill L4650-4663]",
    },
    # --- Inferred / Unverified Knowledge Explicitly Marked ---
    {
        "seed_key": "cb_inferred_smaug_alignment_pull_estimator",
        "knowledge_origin": "inferred",
        "subject": "alignment pull",
        "domain": "combat_mechanic",
        "predicate": "victim_alignment_estimation",
        "source_text": (
            "Cartobot inferred SMAUG alignment shift heuristic: observing alignment delta d from baseline B below 1000 "
            "estimates victim alignment ~ B - 500 - 20*d (scaled by 1/4 below B=350), predicting future direction of pull."
        ),
        "effects": {"formula": "B - 500 - 20*d", "low_align_threshold": 350, "low_align_scale": 0.25},
        "is_ambiguous": True,
        "ambiguity_reason": "inferred_heuristic_requires_live_DoD_calibration",
        "evidence": "[cartobot/dodbot.py L7517-7523] Inferred from Knat/sprite alignment steps.",
    },
    {
        "seed_key": "cb_unverified_bank_branch_fees_and_syntax",
        "knowledge_origin": "unverified",
        "subject": "bank transaction syntax",
        "domain": "economy",
        "predicate": "deposit_withdraw_tax_unknown",
        "source_text": (
            "Exact deposit/withdraw coin-unit syntax and whether regional banks charge transaction taxes/fees remain unverified across all DoD towns."
        ),
        "effects": {"requires_live_verification": True},
        "is_ambiguous": True,
        "ambiguity_reason": "unverified_regional_bank_syntax_and_fee_rates",
        "evidence": "[cartobot/dodbot.py L5806-5816, L7647] Multiple syntaxes tried adaptively.",
    },
)


def seed_cartobot_knowledge(
    target: KnowledgeManager | BotDatabase,
    *,
    observed_at_utc: Optional[float] = None,
) -> dict[str, Any]:
    """Idempotently assimilate Cartobot knowledge while strictly preserving origin & confidence provenance."""
    if isinstance(target, KnowledgeManager):
        km = target
    elif isinstance(target, BotDatabase):
        km = KnowledgeManager(target)
    else:
        raise TypeError(f"Expected KnowledgeManager or BotDatabase, got {type(target).__name__}")

    now_f = km._now_epoch(observed_at_utc)
    created = 0
    unchanged = 0
    claim_ids: list[int] = []
    by_origin: dict[str, int] = {}
    by_seed_key: dict[str, int] = {}

    for spec in CARTOBOT_KNOWLEDGE_SEEDS:
        origin = str(spec.get("knowledge_origin") or "unverified").strip().lower()
        if origin not in ALLOWED_KNOWLEDGE_ORIGINS:
            origin = "unverified"
        clean_subj = str(spec["subject"]).strip()
        norm_subj = normalize_subject(clean_subj)
        clean_dom = str(spec["domain"]).strip().lower()
        clean_pred = str(spec["predicate"]).strip().lower()
        norm_cond, scalar = normalize_conditions(spec.get("conditions"))
        effects = dict(spec.get("effects") or {})
        restrictions = dict(spec.get("restrictions") or {})
        src_text = str(spec["source_text"]).strip()
        ev_text = str(spec.get("evidence") or src_text).strip()
        is_amb = bool(spec.get("is_ambiguous", origin in ("inferred", "unverified")))
        amb_reason = spec.get("ambiguity_reason")
        if is_amb and not amb_reason:
            amb_reason = f"cartobot_{origin}_pending_local_verification"

        # Preserve external Cartobot provenance without falsely masquerading as locally verified live DoD data
        src_type = "help" if origin == "documented" else "player"
        ckey, slot, asig = build_claim_identity(
            domain=clean_dom,
            subject=clean_subj,
            predicate=clean_pred,
            claim_summary=src_text,
            conditions=norm_cond,
            effects=effects,
            restrictions=restrictions,
            applicable_min_level=scalar["applicable_min_level"],
            applicable_max_level=scalar["applicable_max_level"],
        )
        claim = km.db.upsert_knowledge_claim(
            claim_key=ckey,
            conflict_slot_key=slot,
            assertion_sig=asig,
            domain=clean_dom,
            subject=clean_subj,
            norm_subject=norm_subj,
            predicate=clean_pred,
            claim_summary=src_text,
            source_type=src_type,
            source_table="cartobot_source_bundle",
            source_topic=f"cartobot:{origin}",
            source_entity=clean_subj,
            source_text=src_text,
            source_text_hash=sha256_text(src_text),
            parser_version=CARTOBOT_KNOWLEDGE_PARSER_VERSION,
            applicable_class=scalar["applicable_class"],
            applicable_race=scalar["applicable_race"],
            applicable_alignment=scalar["applicable_alignment"],
            applicable_min_level=scalar["applicable_min_level"],
            applicable_max_level=scalar["applicable_max_level"],
            applicable_context=scalar["applicable_context"],
            conditions=norm_cond,
            effects=effects,
            restrictions=restrictions,
            is_ambiguous=is_amb,
            ambiguity_reason=amb_reason,
            metadata={
                "seed_key": spec["seed_key"],
                "seed_version": CARTOBOT_KNOWLEDGE_SEED_VERSION,
                "knowledge_origin": origin,
                "verified_locally": False,
                "cartobot_evidence": ev_text,
            },
            observed_at_utc=now_f,
            supersede_same_topic_revisions=False,
        )
        cid = int(claim["id"])
        act = claim.get("action")
        if act == "created":
            created += 1
            km._link_conflicts_for_claim(claim, observed_at_utc=now_f)
        else:
            unchanged += 1
        claim_ids.append(cid)
        by_seed_key[spec["seed_key"]] = cid
        by_origin[origin] = by_origin.get(origin, 0) + 1

    return {
        "seed_version": CARTOBOT_KNOWLEDGE_SEED_VERSION,
        "seed_count": len(CARTOBOT_KNOWLEDGE_SEEDS),
        "claims_created": created,
        "claims_unchanged": unchanged,
        "claim_ids": claim_ids,
        "by_origin": by_origin,
        "by_seed_key": by_seed_key,
    }


def get_claims_by_knowledge_origin(
    target: KnowledgeManager | BotDatabase,
    origin: Optional[str] = None,
    *,
    limit: int = 500,
) -> list[dict[str, Any]]:
    """Query active knowledge claims filtered by provenance origin tag."""
    km = target if isinstance(target, KnowledgeManager) else KnowledgeManager(target)
    return km.get_claims_by_knowledge_origin(origin, limit=limit)


def import_cartobot_bundle(
    target: KnowledgeManager | BotDatabase,
    *,
    bundle_path: Optional[str | Path] = None,
    observed_at_utc: Optional[float] = None,
) -> dict[str, Any]:
    """Parse Cartobot source bundle and idempotently persist claims into `target`."""
    from dod_bot_pkg.cartobot_importer import import_cartobot_bundle as _import_bundle

    return _import_bundle(
        target,
        bundle_path=bundle_path,
        observed_at_utc=observed_at_utc,
    )


def query_imported_cartobot_knowledge(
    target: KnowledgeManager | BotDatabase,
    *,
    category: Optional[str] = None,
    origin: Optional[str] = None,
    vnum: Optional[int] = None,
    limit: int = 500,
) -> list[dict[str, Any]]:
    """Query persisted Cartobot source-bundle claims from SQLite without external source files."""
    db = target.db if isinstance(target, KnowledgeManager) else target
    claims = db.query_knowledge_claims(
        domain=category.strip().lower() if category else None,
        include_inactive=False,
        include_evidence=False,
        limit=max(1, int(limit)),
    )
    out: list[dict[str, Any]] = []
    want_origin = origin.strip().lower() if origin else None
    for c in claims:
        if c.get("source_table") != "cartobot_source_bundle":
            continue
        meta = c.get("metadata") or {}
        if want_origin and str(meta.get("knowledge_origin") or "").lower() != want_origin:
            continue
        if vnum is not None:
            eff = c.get("effects") or {}
            v_lo = eff.get("vnum_min")
            v_hi = eff.get("vnum_max")
            in_range = v_lo is not None and v_hi is not None and int(v_lo) <= int(vnum) <= int(v_hi)
            in_any_ranges = any(
                isinstance(r, (list, tuple)) and len(r) == 2 and int(r[0]) <= int(vnum) <= int(r[1])
                for r in (eff.get("vnum_ranges") or [])
            )
            in_text = f"#{int(vnum)}" in str(c.get("source_text") or "")
            if not (in_range or in_any_ranges or in_text):
                continue
        out.append(c)
    return out


def get_cartobot_avoid_advisory_for_vnum(
    target: KnowledgeManager | BotDatabase,
    vnum: int,
    *,
    player_level: Optional[int] = None,
) -> list[dict[str, Any]]:
    """Return unverified Cartobot hazard/avoid-range advisories matching `vnum` (plus REOPEN_MARGIN)."""
    hazards = query_imported_cartobot_knowledge(target, category="world_hazard", vnum=vnum, limit=200)
    advisories: list[dict[str, Any]] = []
    for c in hazards:
        eff = c.get("effects") or {}
        until_lvl = eff.get("avoid_until_level")
        eff_reopen = eff.get("effective_reopen_level") or (int(until_lvl) + 2 if until_lvl is not None else None)
        advisory_active = (
            player_level is None
            or eff_reopen is None
            or int(player_level) < int(eff_reopen)
        )
        advisories.append(
            {
                "subject": c["subject"],
                "vnum_min": eff.get("vnum_min"),
                "vnum_max": eff.get("vnum_max"),
                "avoid_until_level": until_lvl,
                "effective_reopen_level": eff_reopen,
                "advisory_active": advisory_active,
                "verified_locally": False,
                "knowledge_origin": (c.get("metadata") or {}).get("knowledge_origin"),
                "source_text": c["source_text"],
            }
        )
    return advisories


def get_cartobot_import_summary(target: KnowledgeManager | BotDatabase) -> dict[str, Any]:
    """Return persisted DB summary of all Cartobot-integrated knowledge (across restarts)."""
    db = target.db if isinstance(target, KnowledgeManager) else target
    rows = db.conn.execute(
        """
        SELECT domain, source_type, verification_status, is_ambiguous, metadata_json
        FROM knowledge_claims
        WHERE active = 1 AND source_table = 'cartobot_source_bundle'
        """
    ).fetchall()
    by_cat: dict[str, int] = {}
    by_origin: dict[str, int] = {}
    by_src_type: dict[str, int] = {}
    verified_locally_true = 0
    for r in rows:
        dom = str(r["domain"])
        by_cat[dom] = by_cat.get(dom, 0) + 1
        st = str(r["source_type"])
        by_src_type[st] = by_src_type.get(st, 0) + 1
        try:
            meta = json.loads(r["metadata_json"] or "{}")
        except Exception:
            meta = {}
        org = str(meta.get("knowledge_origin") or "unverified")
        by_origin[org] = by_origin.get(org, 0) + 1
        if meta.get("verified_locally"):
            verified_locally_true += 1
    ledger = db.get_kv("cartobot_bundle_import_ledger")
    return {
        "total_active_cartobot_claims": len(rows),
        "by_category": dict(sorted(by_cat.items())),
        "by_origin": dict(sorted(by_origin.items())),
        "by_source_type": dict(sorted(by_src_type.items())),
        "verified_locally_true_count": verified_locally_true,
        "ledger": ledger,
    }


if __name__ == "__main__":
    import argparse

    ap = argparse.ArgumentParser(description="Seed Phase 3B player-supplied DoD knowledge claims.")
    ap.add_argument("--db", default="dod_master.db", help="Path to SQLite database")
    ap.add_argument("--player", default="player_brief", help="Speaker label for seeded claims")
    ap.add_argument("--empirical", action="store_true", help="Also seed verified empirical log mechanics")
    ap.add_argument("--cartobot", action="store_true", help="Also seed provenance-tagged Cartobot knowledge")
    ap.add_argument("--bundle", default=None, help="Optional Cartobot source bundle path")
    args = ap.parse_args()

    _db = BotDatabase(args.db)
    try:
        res: dict[str, Any] = seed_player_knowledge(_db, player_name=args.player)
        if args.empirical:
            res = {
                "player_seed": res,
                "empirical_seed": seed_empirical_log_knowledge(_db),
            }
        if args.cartobot:
            if not isinstance(res, dict) or "player_seed" not in res:
                res = {"player_seed": res}
            res["cartobot_seed"] = seed_cartobot_knowledge(_db)
            from dod_bot_pkg.cartobot_importer import resolve_cartobot_bundle_path

            _bpath = resolve_cartobot_bundle_path(args.bundle)
            if _bpath.exists():
                res["cartobot_bundle_import"] = import_cartobot_bundle(_db, bundle_path=_bpath)
        print(json.dumps(res, indent=2, sort_keys=True))
    finally:
        _db.close()


