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
import math
import re
import uuid
from typing import Any, Callable, Optional

from dod_bot_pkg.config import KNOWN_CLASSES, KNOWN_RACES
from dod_bot_pkg.db import (
    BotDatabase,
    VALID_CLAIM_PROVENANCES,
    VALID_DISCOVERY_STATUSES,
    WORLD_INTEL_CATEGORIES,
    WORLD_INTEL_PROVENANCE_RANK,
)
from dod_bot_pkg.parser import normalize_boxed_help_text, strip_ansi

# Conservative two-sided ~95% t critical values (df = n - 1) for small sample validation
_T_CRIT_95: dict[int, float] = {
    1: 12.706, 2: 4.303, 3: 3.182, 4: 2.776, 5: 2.571,
    6: 2.447, 7: 2.365, 8: 2.306, 9: 2.262, 10: 2.228,
    11: 2.201, 12: 2.179, 13: 2.160, 14: 2.145, 15: 2.131,
    20: 2.086, 25: 2.060, 30: 2.042,
}


def _t_critical_95(n: int) -> float:
    if n <= 1:
        return 12.706
    df = n - 1
    if df in _T_CRIT_95:
        return _T_CRIT_95[df]
    if df > 30:
        return 1.96
    keys = sorted(_T_CRIT_95.keys())
    for k in keys:
        if k >= df:
            return _T_CRIT_95[k]
    return 1.96


def compute_sample_stats(values: list[float]) -> dict[str, Any]:
    """Compute sample mean, sample variance, stddev, standard error, and 95% CI."""
    clean = [float(v) for v in values if v is not None and not math.isnan(float(v))]
    n = len(clean)
    if n == 0:
        return {
            "n": 0,
            "mean": None,
            "min": None,
            "max": None,
            "variance": None,
            "stddev": None,
            "std_error": None,
            "ci95_half_width": None,
            "ci_low": None,
            "ci_high": None,
        }
    mean = sum(clean) / float(n)
    mn = min(clean)
    mx = max(clean)
    if n == 1:
        return {
            "n": 1,
            "mean": round(mean, 4),
            "min": round(mn, 4),
            "max": round(mx, 4),
            "variance": 0.0,
            "stddev": 0.0,
            "std_error": None,
            "ci95_half_width": None,
            "ci_low": round(mn, 4),
            "ci_high": round(mx, 4),
        }
    var = sum((x - mean) ** 2 for x in clean) / float(n - 1)
    std = math.sqrt(max(0.0, var))
    se = std / math.sqrt(float(n))
    hw = _t_critical_95(n) * se
    return {
        "n": n,
        "mean": round(mean, 4),
        "min": round(mn, 4),
        "max": round(mx, 4),
        "variance": round(var, 4),
        "stddev": round(std, 4),
        "std_error": round(se, 4),
        "ci95_half_width": round(hw, 4),
        "ci_low": round(mean - hw, 4),
        "ci_high": round(mean + hw, 4),
    }


def detect_trial_confounders(
    pre_state: Optional[dict[str, Any]],
    post_state: Optional[dict[str, Any]],
    plain_lines: list[str],
    *,
    command: str = "",
    expected_target: Optional[str] = None,
    allow_gear_swap: bool = False,
) -> tuple[bool, list[str]]:
    """Detect regeneration, healing, extra combatants, gear swaps, or missing vitals in a trial."""
    reasons: list[str] = []
    pre = pre_state or {}
    post = post_state or {}
    lines = [strip_ansi(str(l)).strip() for l in (plain_lines or []) if strip_ansi(str(l)).strip()]
    joined = "\n".join(lines).lower()

    if not lines:
        reasons.append("empty_server_response")
    if pre.get("hp_cur") is None or post.get("hp_cur") is None:
        reasons.append("missing_vitals_or_prompt")
    if re.search(
        r"\b(?:you regenerate|natural regeneration|tick of regeneration|feel regenerated|wounds? regenerates?)\b",
        joined,
    ) or (re.search(r"\bregeneration\b", joined) and "regeneration" not in command.lower()):
        reasons.append("regeneration_tick")
    if re.search(r"\b(?:heals you|light wounds mend|restore \d+ (?:hit ?points?|hp)|feel much better)\b", joined):
        reasons.append("healing_tick")
    if (
        pre.get("hp_cur") is not None
        and post.get("hp_cur") is not None
        and int(post["hp_cur"]) > int(pre["hp_cur"])
        and "heal" not in command.lower()
        and "rest" not in command.lower()
        and "sleep" not in command.lower()
    ):
        reasons.append("unexpected_hp_increase")

    if re.search(r"\b(?:arrives from|joins the fight|is fighting you)\b", joined) and len(lines) >= 2:
        # Check if multiple distinct attackers hit the player
        attackers: set[str] = set()
        for ln in lines:
            m_inc = re.match(r"^(.+?)(?:'s|s')\s+.+?\s+you\b", ln, flags=re.IGNORECASE)
            if m_inc:
                attackers.add(m_inc.group(1).strip().lower())
        if len(attackers) >= 2:
            reasons.append("multiple_combatants")
        elif expected_target and attackers and all(expected_target.lower() not in a for a in attackers):
            reasons.append("unexpected_combatant")

    if not allow_gear_swap:
        if re.match(r"^(?:wear|wield|remove|hold|swap)\b", command.strip(), flags=re.IGNORECASE):
            reasons.append("equipment_swap")
        elif pre.get("armor") is not None and post.get("armor") is not None and pre.get("armor") != post.get("armor"):
            reasons.append("armor_changed_mid_trial")

    if re.search(r"\b(?:lost your concentration|you have been killed|you flee|too stunned|disconnected)\b", joined):
        reasons.append("trial_interrupted")

    deduped = list(dict.fromkeys(reasons))
    return bool(deduped), deduped


def evaluate_controlled_hypothesis(
    control_values: list[float],
    treatment_values: list[float],
    *,
    expected_value: Optional[float] = None,
    direction: str = "match_expected",
    min_trials: int = 3,
    min_controls: int = 2,
    tolerance_abs: Optional[float] = None,
    context_groups: Optional[dict[str, list[float]]] = None,
) -> dict[str, Any]:
    """Evaluate statistical validity over clean control & treatment trial samples.

    Returns status in ('untested', 'piloted', 'validated', 'refuted', 'context-dependent').
    """
    ctrl_stats = compute_sample_stats(control_values)
    treat_stats = compute_sample_stats(treatment_values)
    n_c = int(ctrl_stats["n"])
    n_t = int(treat_stats["n"])

    if n_t == 0 and n_c == 0:
        return {
            "status": "untested",
            "confidence": 0.0,
            "control_stats": ctrl_stats,
            "treatment_stats": treat_stats,
            "effect_delta": None,
            "pooled_std_error": None,
            "uncertainty_bound": None,
            "context_stats": {},
            "note": "No clean trials recorded yet.",
        }

    # Analyze context variation across clean groups if provided
    ctx_stats: dict[str, dict[str, Any]] = {}
    if context_groups:
        for ck, vals in context_groups.items():
            st_c = compute_sample_stats(vals)
            if st_c["n"] > 0:
                ctx_stats[str(ck)] = st_c

    significant_ctx_diff = False
    if len(ctx_stats) >= 2:
        qualified = [s for s in ctx_stats.values() if int(s["n"]) >= 2 and s["mean"] is not None]
        if len(qualified) >= 2:
            qualified.sort(key=lambda s: float(s["mean"]))
            lo_s, hi_s = qualified[0], qualified[-1]
            diff = abs(float(hi_s["mean"]) - float(lo_s["mean"]))
            se_lo = float(lo_s["std_error"] or 0.0)
            se_hi = float(hi_s["std_error"] or 0.0)
            comb_se = math.sqrt(se_lo ** 2 + se_hi ** 2)
            rel_threshold = max(0.5, 0.15 * max(abs(float(hi_s["mean"])), 1.0))
            if comb_se > 0.0:
                significant_ctx_diff = diff > max(rel_threshold, 2.0 * comb_se)
            else:
                significant_ctx_diff = diff > rel_threshold

    eff_delta = None
    pooled_se = None
    if ctrl_stats["mean"] is not None and treat_stats["mean"] is not None:
        eff_delta = round(float(treat_stats["mean"]) - float(ctrl_stats["mean"]), 4)
        se_c = float(ctrl_stats["std_error"] or 0.0)
        se_t = float(treat_stats["std_error"] or 0.0)
        pooled_se = round(math.sqrt(se_c ** 2 + se_t ** 2), 4)

    unc_bound = treat_stats["ci95_half_width"]
    if pooled_se is not None and pooled_se > 0:
        unc_bound = round(1.96 * pooled_se, 4)

    need_controls = max(0, int(min_controls))
    need_treat = max(2, int(min_trials))
    if n_t < need_treat or (need_controls > 0 and n_c < need_controls and direction in ("higher_better", "lower_better")):
        conf = round(min(0.49, (n_t / float(need_treat)) * 0.45), 4)
        return {
            "status": "piloted",
            "confidence": conf,
            "control_stats": ctrl_stats,
            "treatment_stats": treat_stats,
            "effect_delta": eff_delta,
            "pooled_std_error": pooled_se,
            "uncertainty_bound": unc_bound,
            "context_stats": ctx_stats,
            "note": f"Insufficient clean sample size (treatment={n_t}/{need_treat}, control={n_c}/{need_controls}).",
        }

    if significant_ctx_diff:
        conf = round(min(0.92, 0.55 + min(n_t, 12) * 0.03), 4)
        return {
            "status": "context-dependent",
            "confidence": conf,
            "control_stats": ctrl_stats,
            "treatment_stats": treat_stats,
            "effect_delta": eff_delta,
            "pooled_std_error": pooled_se,
            "uncertainty_bound": unc_bound,
            "context_stats": ctx_stats,
            "note": "Clean outcomes diverge significantly across contexts; scoped by context.",
        }

    t_mean = float(treat_stats["mean"])
    t_se = float(treat_stats["std_error"] or 0.0)
    t_hw = float(treat_stats["ci95_half_width"] or 0.0)

    if direction == "higher_better" and eff_delta is not None:
        margin = max(0.0, 1.5 * float(pooled_se or 0.0))
        if eff_delta > margin and eff_delta > 0.0:
            z = (eff_delta / float(pooled_se)) if (pooled_se and pooled_se > 0) else float(n_t)
            conf = round(min(0.99, 0.65 + min(0.34, z * 0.06)), 4)
            return {
                "status": "validated",
                "confidence": conf,
                "control_stats": ctrl_stats,
                "treatment_stats": treat_stats,
                "effect_delta": eff_delta,
                "pooled_std_error": pooled_se,
                "uncertainty_bound": unc_bound,
                "context_stats": ctx_stats,
                "note": f"Treatment improved over control by {eff_delta:+.3f} (n_treat={n_t}, n_ctrl={n_c}).",
            }
        if eff_delta <= -margin and eff_delta < 0.0:
            return {
                "status": "refuted",
                "confidence": round(min(0.95, 0.65 + min(0.30, n_t * 0.05)), 4),
                "control_stats": ctrl_stats,
                "treatment_stats": treat_stats,
                "effect_delta": eff_delta,
                "pooled_std_error": pooled_se,
                "uncertainty_bound": unc_bound,
                "context_stats": ctx_stats,
                "note": f"Treatment underperformed control by {eff_delta:+.3f}.",
            }
        return {
            "status": "piloted",
            "confidence": round(min(0.55, 0.30 + n_t * 0.03), 4),
            "control_stats": ctrl_stats,
            "treatment_stats": treat_stats,
            "effect_delta": eff_delta,
            "pooled_std_error": pooled_se,
            "uncertainty_bound": unc_bound,
            "context_stats": ctx_stats,
            "note": "Effect within noise/confidence interval; gather more samples.",
        }

    if direction == "lower_better" and eff_delta is not None:
        margin = max(0.0, 1.5 * float(pooled_se or 0.0))
        if eff_delta < -margin and eff_delta < 0.0:
            z = (abs(eff_delta) / float(pooled_se)) if (pooled_se and pooled_se > 0) else float(n_t)
            conf = round(min(0.99, 0.65 + min(0.34, z * 0.06)), 4)
            return {
                "status": "validated",
                "confidence": conf,
                "control_stats": ctrl_stats,
                "treatment_stats": treat_stats,
                "effect_delta": eff_delta,
                "pooled_std_error": pooled_se,
                "uncertainty_bound": unc_bound,
                "context_stats": ctx_stats,
                "note": f"Treatment reduced metric vs control by {eff_delta:+.3f} (n_treat={n_t}, n_ctrl={n_c}).",
            }
        if eff_delta >= margin and eff_delta > 0.0:
            return {
                "status": "refuted",
                "confidence": round(min(0.95, 0.65 + min(0.30, n_t * 0.05)), 4),
                "control_stats": ctrl_stats,
                "treatment_stats": treat_stats,
                "effect_delta": eff_delta,
                "pooled_std_error": pooled_se,
                "uncertainty_bound": unc_bound,
                "context_stats": ctx_stats,
                "note": f"Treatment worsened metric vs control by {eff_delta:+.3f}.",
            }
        return {
            "status": "piloted",
            "confidence": round(min(0.55, 0.30 + n_t * 0.03), 4),
            "control_stats": ctrl_stats,
            "treatment_stats": treat_stats,
            "effect_delta": eff_delta,
            "pooled_std_error": pooled_se,
            "uncertainty_bound": unc_bound,
            "context_stats": ctx_stats,
            "note": "Difference within confidence interval; gather more samples.",
        }

    # Single-arm or expected-value hypothesis (e.g., mana cost, duration, binary success rate)
    if expected_value is not None:
        exp_f = float(expected_value)
        tol = float(tolerance_abs) if tolerance_abs is not None else max(0.5, 0.1 * abs(exp_f), t_hw)
        if abs(t_mean - exp_f) <= tol:
            conf = round(min(0.99, 0.68 + min(0.31, n_t * 0.05)), 4)
            return {
                "status": "validated",
                "confidence": conf,
                "control_stats": ctrl_stats,
                "treatment_stats": treat_stats,
                "effect_delta": round(t_mean - exp_f, 4),
                "pooled_std_error": round(t_se, 4),
                "uncertainty_bound": unc_bound or 0.0,
                "context_stats": ctx_stats,
                "note": f"Observed mean {t_mean:.3f} matches expected {exp_f:.3f} within +/-{tol:.3f} (n={n_t}).",
            }
        margin_refute = max(tol, 1.5 * float(t_se or 0.0))
        if abs(t_mean - exp_f) > margin_refute:
            return {
                "status": "refuted",
                "confidence": round(min(0.97, 0.70 + min(0.27, n_t * 0.05)), 4),
                "control_stats": ctrl_stats,
                "treatment_stats": treat_stats,
                "effect_delta": round(t_mean - exp_f, 4),
                "pooled_std_error": round(t_se, 4),
                "uncertainty_bound": unc_bound or 0.0,
                "context_stats": ctx_stats,
                "note": f"Observed mean {t_mean:.3f} contradicts expected {exp_f:.3f} (n={n_t}).",
            }

    # Pure empirical discovery with consistent repeated trials and no expected_value constraint
    rel_se = (t_se / max(abs(t_mean), 1.0)) if n_t >= 2 else 1.0
    if rel_se <= 0.35 or float(treat_stats["stddev"] or 0.0) <= max(1.0, 0.5 * abs(t_mean)):
        conf = round(min(0.98, 0.65 + min(0.33, n_t * 0.05)), 4)
        return {
            "status": "validated",
            "confidence": conf,
            "control_stats": ctrl_stats,
            "treatment_stats": treat_stats,
            "effect_delta": eff_delta if eff_delta is not None else round(t_mean, 4),
            "pooled_std_error": pooled_se if pooled_se is not None else round(t_se, 4),
            "uncertainty_bound": unc_bound or 0.0,
            "context_stats": ctx_stats,
            "note": f"Empirical estimate mean={t_mean:.3f}, std={treat_stats['stddev']} across n={n_t} clean trials.",
        }
    return {
        "status": "piloted",
        "confidence": round(min(0.55, 0.30 + n_t * 0.04), 4),
        "control_stats": ctrl_stats,
        "treatment_stats": treat_stats,
        "effect_delta": eff_delta,
        "pooled_std_error": pooled_se,
        "uncertainty_bound": unc_bound,
        "context_stats": ctx_stats,
        "note": "High variance across trials; additional replication required.",
    }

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


_TOWN_BLACKMOOR_RE = re.compile(r"\btown\s+of\s+blackmoor\b", re.IGNORECASE)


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
        tokens = [t.strip() for t in re.split(r"[,;/|\s]+", flags) if t.strip()]
        cleaned: list[str] = []
        for t in tokens:
            if t.lower() in ("danger", "dangerous"):
                cleaned.append("town_caution_ignored")
            else:
                cleaned.append(t)
        return ",".join(dict.fromkeys(cleaned))
    return flags


def get_cartobot_area_intelligence(
    db: BotDatabase, area_name: Optional[str] = None
) -> dict[str, Any]:
    """Return offline-available intelligence summary from persisted Cartobot tables."""
    areas = db.list_cartobot_areas()
    rooms = db.list_cartobot_rooms(area=area_name)
    mobs = db.list_cartobot_mobs()
    items = db.list_cartobot_items(area_name=area_name)
    passages = db.list_cartobot_passages()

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
        if (not area_name)
        or int(e["from_vnum"]) in vnums
        or (e.get("to_vnum") is not None and int(e["to_vnum"]) in vnums)
    ]
    discrepancies = [
        d for d in db.list_cartobot_discrepancies(limit=5000)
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
        "latest_snapshot": db.get_latest_cartobot_snapshot(),
    }


def load_cartobot_web_cache(db: BotDatabase) -> dict[str, Any]:
    """Load persisted Cartobot snapshot summary safely from DB without network I/O."""
    summary = db.get_cartobot_world_summary()
    latest = summary.get("latest_snapshot")
    return {
        "cached": bool(summary["counts"].get("cartobot_rooms", 0) > 0 or summary["counts"].get("cartobot_areas", 0) > 0),
        "latest_snapshot": latest,
        "counts": summary["counts"],
        "discrepancies_by_category": summary["discrepancies_by_category"],
    }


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
        unboxed = normalize_boxed_help_text(plain) or plain
        lines = unboxed.splitlines()
        plain_low = unboxed.lower()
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

        for m in _COST_RE.finditer(unboxed):
            unit = m.group(2).lower().replace(" ", "_")
            costs.setdefault(unit, f"{m.group(1)} {m.group(2)}")

        min_level = int(row["min_level"] or 0)
        m_min = _MIN_LEVEL_RE.search(unboxed)
        if m_min:
            min_level = max(min_level, int(m_min.group(1)))

        level_range: Optional[tuple[int, int]] = None
        m_rng = _LEVEL_RANGE_RE.search(unboxed)
        if m_rng:
            level_range = (int(m_rng.group(1)), int(m_rng.group(2)))

        prereqs: list[str] = []
        for m in _PREREQ_INLINE_RE.finditer(unboxed):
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
        immunities = [x for m in _IMMUNITY_RE.finditer(unboxed) for x in _clean_list_field(m.group(1))]
        resistances = [x for m in _RESIST_RE.finditer(unboxed) for x in _clean_list_field(m.group(1))]
        vulnerabilities = [x for m in _VULN_RE.finditer(unboxed) for x in _clean_list_field(m.group(1))]

        item_stats: dict[str, int] = {}
        for m in _ITEM_STAT_RE.finditer(unboxed):
            stat_name = m.group(1).lower().replace(" ", "_")
            try:
                item_stats[stat_name] = int(m.group(2))
            except ValueError:
                pass
        item_flags = sorted({m.group(1).lower() for m in _ITEM_FLAG_RE.finditer(unboxed)})
        wear_slots: list[str] = []
        for m in _WEAR_SLOT_RE.finditer(unboxed):
            wear_slots.extend(_clean_list_field(m.group(1)))
        dropped_by = [m.group(1).strip(" .:'\"") for m in _DROP_RE.finditer(unboxed)]
        sold_by = [m.group(1).strip(" .:'\"") for m in _SOLD_BY_RE.finditer(unboxed)]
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
        plain_orig_low = plain.lower()
        is_chronicle_area = bool(
            "chronicles of the dod" in plain_orig_low
            or "chronicles of the dawn of demise" in plain_orig_low
        )
        is_command = (is_registered_cmd or (bool(syntaxes) and not is_spell and not is_skill)) and not is_chronicle_area
        is_quest = bool(quest_givers or quest_rewards) or (
            not is_chronicle_area
            and bool(
                "quest" in kw_low
                or kw_low == "test"
                or kw_low.startswith("kill ")
                or re.search(r"\b(?:quest\s+objective|complete\s+this\s+quest|quest\s+master|quest\s+line)\b", plain_low)
            )
        )
        is_area = is_known_area or is_chronicle_area or (
            not is_quest
            and (
                bool(author)
                or bool(
                    level_range and (location_hints or re.search(r"\b(?:area|zone|region|city|town|dungeon|forest|valley|island|castle|tower|keep|plains|swamp|cavern)\b", plain_low))
                )
            )
        )
        is_shop = bool(shop_goods or sold_by) or (
            not is_chronicle_area
            and bool(
                re.search(r"\b(?:shopkeeper|general\s+store|armory|weapon\s+shop|magic\s+shop|merchant|buy\s+and\s+sell|appraise)\b", plain_low)
            )
        )
        is_item = bool(wear_slots or (item_stats and (item_flags or dropped_by or sold_by))) or bool(
            re.search(r"\b(?:artifact|weapon\s+damage|damage\s+dice|item\s+flags|worn\s+on|this\s+item|this\s+potion|this\s+scroll)\b", plain_low)
        )
        is_mob = bool(mob_drops or immunities or vulnerabilities or resistances) and not is_spell and not is_race and not is_class and not is_chronicle_area
        if not is_mob and not is_chronicle_area and re.search(r"\b(?:this\s+mob|this\s+monster|boss\s+mob|aggressive\s+mob|guards?\s+the|inhabits?\s+the|spawns?\s+in)\b", plain_low):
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
            area_min_lvl: Optional[int] = level_range[0] if level_range else (int(m_min.group(1)) if m_min else None)
            area_max_lvl: Optional[int] = level_range[1] if level_range else None
            self._record_entry(
                category="area",
                name=area_name_resolved,
                source_topic=kw,
                source_sha256=doc_sha,
                summary=first_summary,
                structured={
                    "area_name": area_name_resolved,
                    "author": author,
                    "min_level": area_min_lvl,
                    "max_level": area_max_lvl,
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

        claims_extracted = self.extract_help_claims_for_topic(
            kw,
            unboxed,
            source_sha256=doc_sha,
            syntaxes=syntaxes,
            costs=costs,
            min_level=min_level,
            level_range=level_range,
            requirements=requirements + prereqs,
            restrictions=restrictions,
            immunities=immunities,
            resistances=resistances,
            vulnerabilities=vulnerabilities,
            wear_slots=wear_slots,
            item_stats=item_stats,
            travel_methods=travel_methods_found,
            is_spell=is_spell,
            is_skill=is_skill,
            is_area=is_area,
            is_mob=is_mob,
            is_item=is_item,
        )

        return {
            "keyword": kw,
            "indexed": True,
            "sha256": doc_sha,
            "categories": sorted(categories_written),
            "maps_extracted": len(maps),
            "claims_extracted": len(claims_extracted),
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

    def _persistent_table_search(
        self,
        table: str,
        query: str = "",
        *,
        candidate_columns: tuple[str, ...] = (),
        limit: int = 12,
    ) -> list[dict[str, Any]]:
        """Search only known tables/columns; never interpolate untrusted identifiers."""
        allowed_tables = {
            "mob_drops", "shops", "shop_items", "items", "skills", "help_topics",
            "quest_catalog", "quests", "quest_patterns", "quest_givers",
            "class_refill_methods", "class_crawl_status", "npc_instructions",
            "race_class_allowed", "scroll_requirements", "help_claims", "deities",
            "trainer_locations", "trainers", "rooms", "room_exits",
        }
        if table not in allowed_tables:
            raise ValueError(f"Unsupported contextual knowledge table: {table}")
        exists = self.db.conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name = ?",
            (table,),
        ).fetchone()
        if not exists:
            return []
        columns = {
            str(row["name"])
            for row in self.db.conn.execute(f'PRAGMA table_info("{table}")').fetchall()
        }
        searchable = [c for c in candidate_columns if c in columns]
        params: list[Any] = []
        where = ""
        clean_query = str(query or "").strip()
        if clean_query and searchable:
            where = " WHERE (" + " OR ".join(
                f'LOWER(COALESCE("{column}", \'\')) LIKE ?' for column in searchable
            ) + ")"
            like = f"%{clean_query.casefold()}%"
            params.extend([like] * len(searchable))
        params.append(max(1, min(int(limit), 100)))
        rows = self.db.conn.execute(
            f'SELECT * FROM "{table}"{where} LIMIT ?',
            tuple(params),
        ).fetchall()
        return [dict(row) for row in rows]

    def get_persistent_world_context(
        self,
        *,
        area_name: Optional[str] = None,
        room_vnum: Optional[int] = None,
        query: str = "",
        limit: int = 12,
    ) -> dict[str, Any]:
        """Retrieve durable world data and map references for one planner cycle.

        Cartobot capture rows and imported map assets remain reference evidence
        (never live-verified). An unassociated mob/map is surfaced as unassociated,
        not silently attributed to the current area or room.
        """
        clean_area = str(area_name or "").strip()
        areas = self.db.list_cartobot_areas()
        area = None
        if clean_area:
            area_fold = clean_area.casefold()
            slug_fold = re.sub(r"[^a-z0-9]+", "-", area_fold).strip("-")
            area = next(
                (
                    row for row in areas
                    if str(row.get("area") or "").casefold() == area_fold
                    or str(row.get("slug") or "").casefold() == slug_fold
                ),
                None,
            )
        resolved_area = str(area.get("area")) if area else (clean_area or None)
        area_slug = str(area.get("slug")) if area else None

        rooms = self.db.list_cartobot_rooms(area=resolved_area) if resolved_area else []
        if room_vnum is not None:
            rooms = [row for row in rooms if int(row.get("vnum") or -1) == int(room_vnum)]
        selected_rooms = rooms[:max(1, min(int(limit), 50))]
        selected_vnums = {int(row["vnum"]) for row in selected_rooms if row.get("vnum") is not None}

        if room_vnum is not None:
            exits = self.db.list_cartobot_exits(from_vnum=int(room_vnum))
        elif selected_vnums:
            exits = [
                edge for vnum in sorted(selected_vnums)
                for edge in self.db.list_cartobot_exits(from_vnum=vnum)
            ]
        else:
            exits = []
        exits = exits[:max(1, min(int(limit) * 8, 200))]

        mobs_all = self.db.list_cartobot_mobs()
        qlow = str(query or "").strip().casefold()
        area_mobs = [
            mob for mob in mobs_all
            if resolved_area and any(
                str(value).casefold() == resolved_area.casefold()
                for value in (mob.get("guessed_areas") or [])
            )
        ]
        matched_mobs = [
            mob for mob in mobs_all
            if qlow and (
                qlow in str(mob.get("mob_line") or "").casefold()
                or qlow in str(mob.get("keyword") or "").casefold()
            )
        ]
        mobs = (area_mobs if resolved_area else matched_mobs)[:limit]
        if qlow and matched_mobs:
            seen = {str(x.get("mob_key")) for x in mobs}
            mobs.extend(x for x in matched_mobs if str(x.get("mob_key")) not in seen)
            mobs = mobs[:limit]

        items = self.db.list_cartobot_items(area_name=resolved_area) if resolved_area else self.db.list_cartobot_items()
        if qlow:
            items = [
                item for item in items
                if qlow in str(item.get("item_name") or "").casefold()
                or qlow in str(item.get("how_obtained") or "").casefold()
                or qlow in str(item.get("identified_text") or "").casefold()
            ]
        items = items[:limit]
        passages = self.db.list_cartobot_passages()
        if room_vnum is not None:
            passages = [
                p for p in passages
                if p.get("from_vnum") is None or str(p.get("from_vnum")) == str(room_vnum)
            ]
        passages = passages[:limit]

        map_assets = (
            self.db.list_knowledge_assets(area_slug=area_slug, limit=max(1, min(int(limit), 50)))
            if area_slug else []
        )
        map_asset_refs = [
            {
                "asset_id": row["asset_id"],
                "source_path": row["source_path"],
                "source_sha256": row["source_sha256"],
                "byte_size": row["byte_size"],
                "media_type": row["media_type"],
                "asset_format": row["asset_format"],
                "width": row.get("width"),
                "height": row.get("height"),
                "area_slug": row.get("area_slug"),
                "room_vnum": row.get("room_vnum"),
                "location_status": row.get("location_status"),
                "metadata": row.get("metadata") or {},
                "provenance": row.get("provenance"),
                "verified_locally": False,
            }
            for row in map_assets
        ]

        # These domains are queried through the current schema when available. Empty
        # results are reported as empty; missing tables are reported separately.
        table_specs = {
            "mob_drops": ("mob_name", "item_name"),
            "shops": ("shopkeeper", "area", "raw_list_text"),
            "shop_items": ("item_name", "raw_line"),
            "items": ("name", "keywords", "wear_location", "origin_mob", "spells_line"),
            "skills": ("class", "type", "name"),
            "help_topics": ("primary_keyword", "keywords_raw", "body_plain"),
            "quest_catalog": ("title", "keyword", "story_text", "raw_text", "linked_areas_json", "linked_mobs_json"),
            "quests": ("name", "raw_line", "target_mob", "target_item", "target_area", "rewards_text"),
            "quest_patterns": ("quest_type", "pattern_regex", "source_help_keyword", "entity_groups_json"),
            "quest_givers": ("mob_name", "area", "trigger_text", "requested_phrase"),
            "class_refill_methods": ("class_name", "command", "resource_type", "source"),
            "class_crawl_status": ("class_name", "status", "refusal_message"),
            "npc_instructions": ("npc", "text", "phrase", "context"),
            "race_class_allowed": ("race_name", "class_name", "source_help_topic"),
            "scroll_requirements": ("item_name", "character_name", "result", "raw_text"),
            "help_claims": ("topic", "entity_type", "entity_name", "category", "predicate", "claim_text", "source_snippet"),
            "deities": ("name",),
            "trainer_locations": ("trainer_name", "area", "room_vnum", "trainer_type"),
            "trainers": ("name", "area", "room_vnum", "class_name"),
        }
        searched_domains: dict[str, list[dict[str, Any]]] = {}
        domain_table_presence: dict[str, bool] = {}
        for table, columns in table_specs.items():
            exists = self.db.conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name = ?",
                (table,),
            ).fetchone()
            domain_table_presence[table] = bool(exists)
            if exists and (qlow or table in {"mob_drops", "shops", "shop_items"}):
                searched_domains[table] = self._persistent_table_search(
                    table, qlow, candidate_columns=columns, limit=limit
                )

        world_entities = self.search_entities(qlow, limit=limit) if qlow else []
        world_relationships = (
            self.query_relationships(entity_name=resolved_area, limit=limit)
            if resolved_area else []
        )
        return {
            "query": qlow or None,
            "area": {
                "record": area,
                "resolved": bool(area),
                "source_class": "cartobot_reference",
                "verified_locally": False,
            },
            "current_room_vnum": int(room_vnum) if room_vnum is not None else None,
            "rooms": selected_rooms,
            "room_count_for_area": len(rooms),
            "exits": exits,
            "mobs": mobs,
            "mob_area_association_status": (
                "explicit" if area_mobs else "not_available_in_capture"
            ),
            "unassigned_mob_reference_count": max(0, len(mobs_all) - len(area_mobs)),
            "items": items,
            "routes_and_passages": passages,
            "map_assets": map_asset_refs,
            "searched_domains": searched_domains,
            "domain_table_presence": domain_table_presence,
            "world_knowledge_entities": world_entities,
            "world_relationships": world_relationships,
            "evidence_class": "offline_database_reference",
            "local_verification_performed": False,
        }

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

    # ------------------------------------------------------------------
    # 8. Scientific Discovery Pipeline: Claims, Hypotheses, Experiments & Facts
    # ------------------------------------------------------------------
    @staticmethod
    def _claim_id(topic: str, provenance: str, entity_type: str, entity_name: str, predicate: str, value_key: str) -> str:
        raw = f"{topic.upper()}|{provenance}|{entity_type.lower()}|{entity_name.lower()}|{predicate.lower()}|{value_key.lower()}"
        return "clm_" + hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]

    @staticmethod
    def _find_snippet(plain_text: str, needle: str, fallback: str = "") -> str:
        nlow = needle.strip().lower()
        for ln in (plain_text or "").splitlines():
            s = ln.strip()
            if s and nlow and nlow in s.lower():
                return s[:280]
        return (fallback or needle)[:280]

    def extract_help_claims_for_topic(
        self,
        keyword: str,
        plain_text: str,
        *,
        source_sha256: str = "",
        syntaxes: Optional[list[str]] = None,
        costs: Optional[dict[str, str]] = None,
        min_level: int = 0,
        level_range: Optional[tuple[int, int]] = None,
        requirements: Optional[list[str]] = None,
        restrictions: Optional[list[str]] = None,
        immunities: Optional[list[str]] = None,
        resistances: Optional[list[str]] = None,
        vulnerabilities: Optional[list[str]] = None,
        wear_slots: Optional[list[str]] = None,
        item_stats: Optional[dict[str, int]] = None,
        travel_methods: Optional[list[str]] = None,
        is_spell: bool = False,
        is_skill: bool = False,
        is_area: bool = False,
        is_mob: bool = False,
        is_item: bool = False,
    ) -> list[dict[str, Any]]:
        """Extract explicit documented claims vs inferred mechanics into `help_claims`.

        All newly extracted claims begin with `verification_status='untested'` so they
        are never confused with live empirically validated mechanics.
        """
        kw = str(keyword or "").strip().upper()
        plain = str(plain_text or "").strip()
        if not kw or not plain:
            return []
        sha = source_sha256 or _sha256_text(plain)
        ent_type = (
            "spell" if is_spell else (
                "skill" if is_skill else (
                    "area" if is_area else (
                        "mob" if is_mob else (
                            "item" if is_item else "mechanic"
                        )
                    )
                )
            )
        )
        ent_name = kw.title()
        cmd = f"help {kw.lower()}"
        written: list[dict[str, Any]] = []

        def _add_claim(
            *,
            provenance: str,
            category: str,
            predicate: str,
            claim_text: str,
            structured: dict[str, Any],
            snippet: str,
            value_key: str,
            confidence: float,
        ) -> None:
            cid = self._claim_id(kw, provenance, ent_type, ent_name, predicate, value_key)
            rec = self.db.upsert_help_claim(
                cid,
                topic=kw,
                entity_type=ent_type,
                entity_name=ent_name,
                category=category,
                predicate=predicate,
                claim_text=claim_text,
                structured=structured,
                source_snippet=snippet,
                source_table="help_topics",
                source_command=cmd,
                source_sha256=sha,
                provenance=provenance,
                verification_status="untested",
                confidence=confidence,
            )
            if rec:
                written.append(rec)

        for syn in (syntaxes or []):
            _add_claim(
                provenance="documented_help",
                category="syntax",
                predicate="syntax",
                claim_text=f"{ent_name} documented syntax: {syn}",
                structured={"syntax": syn},
                snippet=self._find_snippet(plain, syn, syn),
                value_key=syn,
                confidence=0.75,
            )

        for unit, val_str in (costs or {}).items():
            m_num = re.search(r"(\d+)", str(val_str))
            num_val = int(m_num.group(1)) if m_num else None
            _add_claim(
                provenance="documented_help",
                category="resource_cost",
                predicate=f"{unit}_cost" if "cost" not in unit else unit,
                claim_text=f"{ent_name} documents {unit} cost: {val_str}",
                structured={"unit": unit, "raw": val_str, "numeric": num_val},
                snippet=self._find_snippet(plain, str(val_str), f"{unit}: {val_str}"),
                value_key=f"{unit}:{val_str}",
                confidence=0.75,
            )

        if int(min_level or 0) > 0:
            _add_claim(
                provenance="documented_help",
                category="requirement",
                predicate="min_level",
                claim_text=f"{ent_name} documents minimum level {int(min_level)}",
                structured={"min_level": int(min_level)},
                snippet=self._find_snippet(plain, str(min_level), f"min_level {min_level}"),
                value_key=f"min_level:{min_level}",
                confidence=0.75,
            )

        if level_range:
            _add_claim(
                provenance="documented_help",
                category="level_range",
                predicate="level_range",
                claim_text=f"{ent_name} documents level range {level_range[0]}-{level_range[1]}",
                structured={"min_level": int(level_range[0]), "max_level": int(level_range[1])},
                snippet=self._find_snippet(plain, str(level_range[0]), f"{level_range[0]}-{level_range[1]}"),
                value_key=f"{level_range[0]}-{level_range[1]}",
                confidence=0.75,
            )

        for req in (requirements or []):
            _add_claim(
                provenance="documented_help",
                category="requirement",
                predicate="requires",
                claim_text=f"{ent_name} requires: {req}",
                structured={"requirement": req},
                snippet=self._find_snippet(plain, req, req),
                value_key=req,
                confidence=0.70,
            )

        for rst in (restrictions or []):
            _add_claim(
                provenance="documented_help",
                category="restriction",
                predicate="restriction",
                claim_text=f"{ent_name} restriction: {rst}",
                structured={"restriction": rst},
                snippet=self._find_snippet(plain, rst, rst),
                value_key=rst,
                confidence=0.70,
            )

        for imm in (immunities or []):
            _add_claim(
                provenance="documented_help",
                category="combat_trait",
                predicate="immune_to",
                claim_text=f"{ent_name} is documented immune to {imm}",
                structured={"trait": imm.lower(), "polarity": "immune"},
                snippet=self._find_snippet(plain, imm, f"immune to {imm}"),
                value_key=f"imm:{imm}",
                confidence=0.70,
            )

        for res in (resistances or []):
            _add_claim(
                provenance="documented_help",
                category="combat_trait",
                predicate="resistant_to",
                claim_text=f"{ent_name} is documented resistant to {res}",
                structured={"trait": res.lower(), "polarity": "resistant"},
                snippet=self._find_snippet(plain, res, f"resistant to {res}"),
                value_key=f"res:{res}",
                confidence=0.70,
            )

        for vuln in (vulnerabilities or []):
            _add_claim(
                provenance="documented_help",
                category="combat_trait",
                predicate="vulnerable_to",
                claim_text=f"{ent_name} is documented vulnerable to {vuln}",
                structured={"trait": vuln.lower(), "polarity": "vulnerable"},
                snippet=self._find_snippet(plain, vuln, f"vulnerable to {vuln}"),
                value_key=f"vuln:{vuln}",
                confidence=0.70,
            )

        for stat_k, stat_v in (item_stats or {}).items():
            _add_claim(
                provenance="documented_help",
                category="item_property",
                predicate=f"stat_{stat_k}",
                claim_text=f"{ent_name} documents stat {stat_k}={stat_v}",
                structured={"stat": stat_k, "value": int(stat_v)},
                snippet=self._find_snippet(plain, stat_k, f"{stat_k} {stat_v}"),
                value_key=f"{stat_k}:{stat_v}",
                confidence=0.70,
            )

        for tm in (travel_methods or []):
            _add_claim(
                provenance="documented_help",
                category="area_travel",
                predicate="travel_method",
                claim_text=f"{ent_name} mentions travel method '{tm}'",
                structured={"travel_method": tm},
                snippet=self._find_snippet(plain, tm, tm),
                value_key=tm,
                confidence=0.65,
            )

        # Distinguish inferred mechanics implied in prose (must be empirically tested)
        inference_patterns = (
            ("works_only_outdoors", re.compile(r"\b(?:only\s+(?:work|cast|used)\s+outdoors?|must\s+be\s+outside)\b", re.I)),
            ("cannot_flee", re.compile(r"\b(?:no\s+flee|cannot\s+flee|prevent(?:s)?\s+fleeing|no-recall)\b", re.I)),
            ("passive_mechanic", re.compile(r"\b(?:automatically\s+(?:triggers?|activates?)|passive(?:ly)?)\b", re.I)),
            ("damage_scaling", re.compile(r"\b(?:scales?\s+with|more\s+damage\s+(?:at|against)|bonus\s+against)\s+([a-z0-9 '\-]{2,32})", re.I)),
            ("duration_hint", re.compile(r"\b(?:lasts?\s+(?:for\s+)?(?:around\s+|approx(?:imately)?\s+)?(\d+)\s+(?:ticks?|rounds?|seconds?|minutes?|hours?))\b", re.I)),
        )
        for pred, pat in inference_patterns:
            m_inf = pat.search(plain)
            if m_inf:
                snip = self._find_snippet(plain, m_inf.group(0), m_inf.group(0))
                _add_claim(
                    provenance="inferred_from_help",
                    category="inferred_mechanic",
                    predicate=pred,
                    claim_text=f"Inferred from {kw}: {snip}",
                    structured={"match": m_inf.group(0), "captured": list(m_inf.groups())},
                    snippet=snip,
                    value_key=m_inf.group(0),
                    confidence=0.45,
                )

        return written

    def extract_all_help_claims(self, *, max_topics: Optional[int] = None) -> dict[str, int]:
        rows = self.db.conn.execute(
            "SELECT primary_keyword, body_plain FROM help_topics WHERE body_plain IS NOT NULL ORDER BY primary_keyword ASC"
        ).fetchall()
        topics = 0
        claims = 0
        for r in rows:
            if max_topics is not None and topics >= max_topics:
                break
            kw = str(r["primary_keyword"]).upper()
            res = self.extract_help_entry(kw)
            if res.get("indexed"):
                topics += 1
                claims += int(res.get("claims_extracted") or 0)
        return {"topics_processed": topics, "claims_extracted": claims}

    def extract_command_claims(
        self,
        command: str,
        plain_text: str,
        *,
        entries: Optional[list[dict[str, Any]]] = None,
    ) -> list[dict[str, Any]]:
        """Extract structured claims from command responses (`commands`, `areas`, `slist`)."""
        cmd_clean = str(command or "").strip().lower()
        plain = str(plain_text or "").strip()
        if not cmd_clean or not plain:
            return []
        sha = _sha256_text(plain)
        written: list[dict[str, Any]] = []

        if cmd_clean == "commands" and entries:
            for e in entries:
                cname = str(e.get("command_name") or "").strip().lower()
                if not cname:
                    continue
                min_lvl = int(e.get("min_level") or 0)
                cid = self._claim_id("COMMANDS", "command_response", "command", cname, "available_at_level", str(min_lvl))
                rec = self.db.upsert_help_claim(
                    cid,
                    topic="COMMANDS",
                    entity_type="command",
                    entity_name=cname,
                    category="command_unlock",
                    predicate="min_level",
                    claim_text=f"Command '{cname}' listed in `commands` at min_level={min_lvl}",
                    structured={"command": cname, "min_level": min_lvl, "category": e.get("category")},
                    source_snippet=f"{cname} (min_level={min_lvl})",
                    source_table="command_registry",
                    source_command=cmd_clean,
                    source_sha256=sha,
                    provenance="command_response",
                    verification_status="untested",
                    confidence=0.80,
                )
                if rec:
                    written.append(rec)
        elif cmd_clean.startswith("slist ") and entries:
            for e in entries:
                sname = str(e.get("name") or "").strip().lower()
                cls_n = str(e.get("class") or cmd_clean.split(None, 1)[1]).strip()
                lvl = int(e.get("level") or 0)
                etype = str(e.get("type") or "skill").lower()
                if not sname:
                    continue
                cid = self._claim_id(f"SLIST:{cls_n}", "command_response", etype, sname, "unlocked_at", f"{cls_n}:{lvl}")
                rec = self.db.upsert_help_claim(
                    cid,
                    topic=f"SLIST:{cls_n.upper()}",
                    entity_type=etype if etype in ("skill", "spell") else "skill",
                    entity_name=sname,
                    category="class_skill",
                    predicate="unlock_level",
                    claim_text=f"{cls_n} unlocks {etype} '{sname}' at level {lvl}",
                    structured={"class": cls_n, "type": etype, "level": lvl, "adept_pct": e.get("adept_pct")},
                    source_snippet=f"{cls_n} Level {lvl}: {sname} ({e.get('adept_pct')}% adept)",
                    source_table="skills",
                    source_command=cmd_clean,
                    source_sha256=sha,
                    provenance="command_response",
                    verification_status="untested",
                    confidence=0.85,
                )
                if rec:
                    written.append(rec)
        elif cmd_clean == "areas":
            for ln in plain.splitlines():
                s = ln.strip()
                if not s:
                    continue
                m_pipe = re.match(
                    r"^([^|]+?)\s*\|\s*([^|]+?)\s*\|\s*(\d+)\s*\|\s*(\d+)\s*-\s*(\d+)\s*\|?\s*$",
                    s,
                )
                if m_pipe:
                    aname = m_pipe.group(2).strip()
                    avg_l = int(m_pipe.group(3))
                    rmin, rmax = int(m_pipe.group(4)), int(m_pipe.group(5))
                    cid = self._claim_id("AREAS", "command_response", "area", aname, "level_range", f"{rmin}-{rmax}")
                    rec = self.db.upsert_help_claim(
                        cid,
                        topic="AREAS",
                        entity_type="area",
                        entity_name=aname,
                        category="area_index",
                        predicate="recommended_level_range",
                        claim_text=f"Area '{aname}' lists recommended levels {rmin}-{rmax} (avg mob lvl {avg_l})",
                        structured={"area": aname, "min_level": rmin, "max_level": rmax, "avg_mob_level": avg_l},
                        source_snippet=s[:280],
                        source_table="areas",
                        source_command=cmd_clean,
                        source_sha256=sha,
                        provenance="command_response",
                        verification_status="untested",
                        confidence=0.80,
                    )
                    if rec:
                        written.append(rec)
        return written

    def create_hypothesis_from_claim(
        self,
        claim_or_id: str | dict[str, Any],
        *,
        test_commands: Optional[list[str]] = None,
        control_commands: Optional[list[str]] = None,
        min_clean_trials: int = 3,
        min_control_trials: int = 0,
        safety_requirements: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        claim: Optional[dict[str, Any]] = None
        if isinstance(claim_or_id, dict):
            claim = claim_or_id
        else:
            row = self.db.conn.execute(
                "SELECT * FROM help_claims WHERE claim_id = ?", (str(claim_or_id),)
            ).fetchone()
            if row:
                claim = dict(row)
                claim["structured"] = self.db._decode_json_field(claim.get("structured_json"), {})
        if not claim:
            raise KeyError(f"Unknown help_claim: {claim_or_id}")

        cid = str(claim["claim_id"])
        ent_type = str(claim["entity_type"])
        ent_name = str(claim["entity_name"])
        pred = str(claim["predicate"])
        hid = "mhyp_" + hashlib.sha1(f"claim:{cid}".encode("utf-8")).hexdigest()[:16]
        existing = self.db.get_mechanic_hypothesis(hid)
        if existing:
            return existing

        st = claim.get("structured") or {}
        if test_commands:
            treat_cmds = list(test_commands)
        elif ent_type == "spell":
            treat_cmds = [f"cast '{ent_name.lower()}'"]
        elif ent_type in ("skill", "command"):
            treat_cmds = [ent_name.lower()]
        else:
            treat_cmds = [ent_name.lower()]

        ctrl_cmds = list(control_commands or [])
        prediction = f"Executing {treat_cmds[0]} will confirm {claim['claim_text']}"
        hyp = self.db.upsert_mechanic_hypothesis(
            hid,
            entity_type=ent_type,
            entity_name=ent_name,
            field_name=pred,
            statement=str(claim["claim_text"]),
            prediction=prediction,
            variables={"claim_structured": st, "topic": claim.get("topic"), "provenance": claim.get("provenance")},
            controls={"control_commands": ctrl_cmds, "require_unconfounded": True},
            expected_observation=json.dumps(st, sort_keys=True),
            safety_requirements=safety_requirements or {"min_hp_pct": 0.65, "command_gate": True, "safe_room_preferred": True},
            source_claim_id=cid,
            undocumented=False,
            status="untested",
            confidence=0.0,
        )
        pid = "prot_" + hid
        self.db.upsert_experiment_protocol(
            pid,
            hypothesis_id=hid,
            name=f"Verify {ent_name}.{pred}",
            entity_type=ent_type,
            entity_name=ent_name,
            field_name=pred,
            control_commands=ctrl_cmds,
            treatment_commands=treat_cmds,
            variables=st,
            confound_checks=["regeneration_tick", "healing_tick", "multiple_combatants", "equipment_swap", "missing_vitals_or_prompt"],
            safety_bounds=safety_requirements or {"min_hp_pct": 0.65, "abort_on_botstop": True},
            min_clean_trials=min_clean_trials,
            min_control_trials=min_control_trials,
        )
        return hyp

    def create_undocumented_hypothesis(
        self,
        *,
        entity_type: str,
        entity_name: str,
        field_name: str,
        statement: str,
        prediction: str,
        treatment_commands: list[str],
        control_commands: Optional[list[str]] = None,
        char_key: Optional[str] = None,
        variables: Optional[dict[str, Any]] = None,
        expected_observation: str = "",
        safety_requirements: Optional[dict[str, Any]] = None,
        min_clean_trials: int = 3,
        min_control_trials: int = 2,
    ) -> dict[str, Any]:
        """Register an explicitly undocumented mechanic hypothesis (e.g., emergent live observation)."""
        hid = "mhyp_" + hashlib.sha1(
            f"undoc:{entity_type.lower()}:{entity_name.lower()}:{field_name.lower()}:{statement.lower()}".encode("utf-8")
        ).hexdigest()[:16]
        existing = self.db.get_mechanic_hypothesis(hid)
        if existing:
            return existing
        hyp = self.db.upsert_mechanic_hypothesis(
            hid,
            char_key=char_key,
            entity_type=entity_type,
            entity_name=entity_name,
            field_name=field_name,
            statement=statement,
            prediction=prediction,
            variables=variables or {},
            controls={"control_commands": list(control_commands or []), "require_unconfounded": True},
            expected_observation=expected_observation,
            safety_requirements=safety_requirements or {"min_hp_pct": 0.65, "command_gate": True},
            source_claim_id=None,
            undocumented=True,
            status="untested",
            confidence=0.0,
        )
        self.db.upsert_experiment_protocol(
            "prot_" + hid,
            hypothesis_id=hid,
            name=f"Probe undocumented {entity_name}.{field_name}",
            entity_type=entity_type,
            entity_name=entity_name,
            field_name=field_name,
            control_commands=list(control_commands or []),
            treatment_commands=list(treatment_commands),
            variables=variables or {},
            confound_checks=["regeneration_tick", "healing_tick", "multiple_combatants", "equipment_swap"],
            safety_bounds=safety_requirements or {"min_hp_pct": 0.65, "abort_on_botstop": True},
            min_clean_trials=min_clean_trials,
            min_control_trials=min_control_trials,
        )
        return hyp

    def generate_hypotheses_from_claims(
        self,
        *,
        limit: int = 50,
        provenances: tuple[str, ...] = ("documented_help", "inferred_from_help", "command_response"),
    ) -> list[dict[str, Any]]:
        """Convert untested help/command claims into durable hypothesis + protocol pairs."""
        claims = self.db.query_help_claims(verification_status="untested", limit=max(1, int(limit) * 2))
        created: list[dict[str, Any]] = []
        for c in claims:
            if len(created) >= limit:
                break
            if str(c.get("provenance")) not in provenances:
                continue
            if str(c.get("category")) not in ("resource_cost", "syntax", "combat_trait", "inferred_mechanic", "class_skill"):
                continue
            created.append(self.create_hypothesis_from_claim(c))
        return created

    def record_controlled_trial(
        self,
        hypothesis_id: str,
        *,
        char_key: str,
        trial_arm: str,
        command: str,
        pre_state: Optional[dict[str, Any]],
        raw_response: str,
        plain_response: str,
        post_state: Optional[dict[str, Any]],
        observed_metric: Optional[float] = None,
        observed_label: str = "",
        started_utc: Optional[float] = None,
        completed_utc: Optional[float] = None,
        context_key: str = "",
        expected_target: Optional[str] = None,
        allow_gear_swap: bool = False,
        extra_confound_reasons: Optional[list[str]] = None,
        provenance: str = "live_observation",
        auto_evaluate: bool = True,
    ) -> dict[str, Any]:
        """Persist one controlled trial, auto-detect confounders, and re-evaluate hypothesis."""
        hyp = self.db.get_mechanic_hypothesis(hypothesis_id)
        if not hyp:
            raise KeyError(f"Unknown mechanic_hypothesis: {hypothesis_id}")
        lines = [ln for ln in str(plain_response or "").splitlines() if ln.strip()]
        confounded, reasons = detect_trial_confounders(
            pre_state,
            post_state,
            lines,
            command=command,
            expected_target=expected_target,
            allow_gear_swap=allow_gear_swap,
        )
        for er in (extra_confound_reasons or []):
            if er and er not in reasons:
                reasons.append(er)
                confounded = True

        pre = pre_state or {}
        post = post_state or {}
        delta: dict[str, Any] = {}
        for k in ("hp_cur", "resource_cur", "mv_cur", "xp_cur", "level", "armor"):
            if pre.get(k) is not None and post.get(k) is not None:
                try:
                    delta[f"{k}_delta"] = int(post[k]) - int(pre[k])
                except (TypeError, ValueError):
                    pass

        st_u = float(started_utc) if started_utc is not None else float(self._wall_clock())
        end_u = float(completed_utc) if completed_utc is not None else float(self._wall_clock())
        trial_id = "trl_" + uuid.uuid4().hex[:16]
        prot_id = "prot_" + hypothesis_id
        if self.db.get_experiment_protocol(prot_id) is None:
            prot_id = None
        trial = self.db.record_experiment_trial(
            trial_id,
            protocol_id=prot_id,
            hypothesis_id=hypothesis_id,
            char_key=char_key,
            trial_arm=trial_arm,
            command=command,
            pre_state=pre,
            raw_response=raw_response,
            plain_response=plain_response,
            post_state=post,
            delta=delta,
            observed_metric=observed_metric,
            observed_label=observed_label,
            started_utc=st_u,
            completed_utc=end_u,
            elapsed_sec=max(0.0, end_u - st_u),
            confounded=confounded,
            confound_reasons=reasons,
            context_key=context_key,
            provenance=provenance,
        )
        evaluation = self.evaluate_hypothesis_trials(hypothesis_id) if auto_evaluate else None
        return {"trial": trial, "evaluation": evaluation}

    def evaluate_hypothesis_trials(
        self,
        hypothesis_id: str,
        *,
        expected_value: Optional[float] = None,
        direction: str = "match_expected",
        min_trials: Optional[int] = None,
        min_controls: Optional[int] = None,
    ) -> dict[str, Any]:
        """Statistically evaluate all persisted trials for `hypothesis_id`, promote
        verified findings into `discovery_facts`, update `help_claims`, and log any
        contradictions against documented claims."""
        hyp = self.db.get_mechanic_hypothesis(hypothesis_id)
        if not hyp:
            raise KeyError(f"Unknown mechanic_hypothesis: {hypothesis_id}")
        prot = self.db.get_experiment_protocol("prot_" + hypothesis_id)
        eff_min_trials = int(min_trials if min_trials is not None else ((prot or {}).get("min_clean_trials") or 3))
        eff_min_ctrl = int(min_controls if min_controls is not None else ((prot or {}).get("min_control_trials") or 0))

        all_trials = self.db.list_experiment_trials(hypothesis_id=hypothesis_id, limit=500)
        total_cnt = len(all_trials)
        conf_cnt = sum(1 for t in all_trials if t.get("confounded"))
        clean_trials = [t for t in all_trials if not t.get("confounded")]

        ctrl_vals: list[float] = []
        treat_vals: list[float] = []
        ctx_groups: dict[str, list[float]] = {}
        for t in clean_trials:
            if t.get("observed_metric") is None:
                continue
            val = float(t["observed_metric"])
            if t.get("trial_arm") == "control":
                ctrl_vals.append(val)
            else:
                treat_vals.append(val)
                ck = str(t.get("context_key") or "").strip()
                if ck:
                    ctx_groups.setdefault(ck, []).append(val)

        # Infer expected numeric value from linked claim if not passed explicitly
        eff_exp = expected_value
        claim_doc: Optional[dict[str, Any]] = None
        if hyp.get("source_claim_id"):
            crow = self.db.conn.execute(
                "SELECT * FROM help_claims WHERE claim_id = ?", (str(hyp["source_claim_id"]),)
            ).fetchone()
            if crow:
                claim_doc = dict(crow)
                claim_doc["structured"] = self.db._decode_json_field(claim_doc.get("structured_json"), {})
                if eff_exp is None:
                    num = claim_doc["structured"].get("numeric")
                    if num is not None:
                        eff_exp = float(num)

        ev = evaluate_controlled_hypothesis(
            ctrl_vals,
            treat_vals,
            expected_value=eff_exp,
            direction=direction,
            min_trials=eff_min_trials,
            min_controls=eff_min_ctrl,
            context_groups=ctx_groups if len(ctx_groups) >= 2 else None,
        )
        t_stats = ev["treatment_stats"]
        status = ev["status"]
        conf = float(ev["confidence"])

        updated_hyp = self.db.upsert_mechanic_hypothesis(
            hypothesis_id,
            char_key=hyp.get("char_key"),
            entity_type=hyp["entity_type"],
            entity_name=hyp["entity_name"],
            field_name=hyp["field_name"],
            statement=hyp["statement"],
            prediction=hyp.get("prediction") or "",
            variables=hyp.get("variables") or {},
            controls=hyp.get("controls") or {},
            expected_observation=hyp.get("expected_observation") or "",
            safety_requirements=hyp.get("safety_requirements") or {},
            source_claim_id=hyp.get("source_claim_id"),
            undocumented=bool(hyp.get("undocumented")),
            status=status,
            confidence=conf,
            trial_count=total_cnt,
            clean_trial_count=len(clean_trials),
            confounded_trial_count=conf_cnt,
            control_count=len(ctrl_vals),
            treatment_count=len(treat_vals),
            mean_effect=t_stats.get("mean"),
            variance_effect=t_stats.get("variance"),
            stddev_effect=t_stats.get("stddev"),
            uncertainty_bound=ev.get("uncertainty_bound"),
            context_summary=ev.get("context_stats") or {},
            resolution_note=str(ev.get("note") or ""),
        )

        # Update linked help_claim status
        if claim_doc is not None:
            self.db.upsert_help_claim(
                claim_doc["claim_id"],
                topic=claim_doc["topic"],
                entity_type=claim_doc["entity_type"],
                entity_name=claim_doc["entity_name"],
                category=claim_doc["category"],
                predicate=claim_doc["predicate"],
                claim_text=claim_doc["claim_text"],
                structured=claim_doc["structured"],
                source_snippet=claim_doc["source_snippet"],
                source_table=claim_doc["source_table"],
                source_command=claim_doc["source_command"],
                source_sha256=claim_doc.get("source_sha256"),
                provenance=claim_doc["provenance"],
                verification_status=status,
                confidence=conf,
            )

        # Promote ONLY validated or context-dependent clean findings into discovery_facts
        if status in ("validated", "context-dependent") and t_stats.get("mean") is not None:
            if status == "context-dependent" and ev.get("context_stats"):
                for ck, cst in ev["context_stats"].items():
                    if int(cst["n"]) < 2:
                        continue
                    fid = "fct_" + hashlib.sha1(
                        f"{hyp['entity_type']}|{hyp['entity_name']}|{hyp['field_name']}|{ck}".encode("utf-8")
                    ).hexdigest()[:16]
                    self.db.upsert_discovery_fact(
                        fid,
                        entity_type=hyp["entity_type"],
                        entity_name=hyp["entity_name"],
                        field_name=hyp["field_name"],
                        fact_value=cst["mean"],
                        summary=f"Context '{ck}': {hyp['entity_name']}.{hyp['field_name']}={cst['mean']} (n={cst['n']})",
                        context_key=ck,
                        status="context-dependent",
                        provenance="empirical_validated",
                        confidence=conf,
                        sample_count=int(cst["n"]),
                        clean_sample_count=int(cst["n"]),
                        mean_val=cst.get("mean"),
                        variance_val=cst.get("variance"),
                        stddev_val=cst.get("stddev"),
                        uncertainty_low=cst.get("ci_low"),
                        uncertainty_high=cst.get("ci_high"),
                        context_conditions={"context_key": ck},
                        supporting_hypothesis_id=hypothesis_id,
                        source_claim_id=hyp.get("source_claim_id"),
                    )
            else:
                fid = "fct_" + hashlib.sha1(
                    f"{hyp['entity_type']}|{hyp['entity_name']}|{hyp['field_name']}|".encode("utf-8")
                ).hexdigest()[:16]
                self.db.upsert_discovery_fact(
                    fid,
                    entity_type=hyp["entity_type"],
                    entity_name=hyp["entity_name"],
                    field_name=hyp["field_name"],
                    fact_value=t_stats["mean"],
                    summary=f"Validated {hyp['entity_name']}.{hyp['field_name']}={t_stats['mean']} +/- {ev.get('uncertainty_bound') or 0.0} (n={t_stats['n']})",
                    context_key="",
                    status="validated",
                    provenance="empirical_validated",
                    confidence=conf,
                    sample_count=total_cnt,
                    clean_sample_count=len(clean_trials),
                    mean_val=t_stats.get("mean"),
                    variance_val=t_stats.get("variance"),
                    stddev_val=t_stats.get("stddev"),
                    uncertainty_low=t_stats.get("ci_low"),
                    uncertainty_high=t_stats.get("ci_high"),
                    supporting_hypothesis_id=hypothesis_id,
                    source_claim_id=hyp.get("source_claim_id"),
                )
            # Also sync into world_knowledge_entries at verified_mechanic tier
            self.record_fact(
                hyp["entity_type"],
                hyp["entity_name"],
                hyp["field_name"],
                t_stats["mean"],
                source=f"hypothesis:{hypothesis_id}",
                provenance="verified_mechanic",
                confidence=conf,
            )

        # If refuted against a documented help claim, persist structured contradiction
        if status == "refuted" and t_stats.get("mean") is not None:
            doc_val_str = str(eff_exp if eff_exp is not None else hyp.get("expected_observation") or "documented")
            doc_src = str((claim_doc or {}).get("source_command") or (claim_doc or {}).get("topic") or "help")
            doc_prov = str((claim_doc or {}).get("provenance") or "documented_help")
            self.db.record_discovery_contradiction(
                entity_type=hyp["entity_type"],
                entity_name=hyp["entity_name"],
                field_name=hyp["field_name"],
                documented_value=doc_val_str,
                documented_source=doc_src,
                documented_provenance=doc_prov,
                observed_value=f"{t_stats['mean']} (n={t_stats['n']}, std={t_stats['stddev']})",
                observed_source=f"hypothesis:{hypothesis_id}",
                observed_provenance="empirical_validated",
                claim_id=hyp.get("source_claim_id"),
                hypothesis_id=hypothesis_id,
                status="open",
                severity=conf,
                notes=str(ev.get("note") or "Live repeated trials refuted documented expectation."),
            )
            self.db.record_knowledge_contradiction(
                entity_type=hyp["entity_type"],
                entity_name=hyp["entity_name"],
                field_name=hyp["field_name"],
                claim_a_value=doc_val_str,
                claim_a_provenance="documented",
                claim_a_source=doc_src,
                claim_a_confidence=0.70,
                claim_b_value=str(t_stats["mean"]),
                claim_b_provenance="verified_mechanic",
                claim_b_source=f"hypothesis:{hypothesis_id}",
                claim_b_confidence=conf,
                status="open",
                resolution_note=str(ev.get("note") or ""),
            )

        return {"hypothesis": updated_hyp, "evaluation": ev}

    def record_affect_duration_sample(
        self,
        affect_name: str,
        duration_sec: float,
        *,
        polarity: str = "buff",
        char_level: Optional[int] = None,
        char_class: Optional[str] = None,
    ) -> dict[str, Any]:
        """Record an elapsed UTC buff/debuff duration observation and promote once n >= 3."""
        norm = str(affect_name or "").strip().lower()
        if not norm:
            return {"recorded": False}
        dur = round(max(0.0, float(duration_sec)), 3)
        samples_map = dict(self.db.get_kv("affect_duration_samples", {}) or {})
        series = list(samples_map.get(norm) or [])
        series.append(dur)
        series = series[-30:]
        samples_map[norm] = series
        self.db.set_kv("affect_duration_samples", samples_map)

        stats = compute_sample_stats(series)
        n = int(stats["n"])
        status = "validated" if n >= 3 else "piloted"
        conf = round(min(0.98, 0.55 + n * 0.08), 4) if n >= 3 else round(0.25 + n * 0.1, 4)
        fid = "fct_" + hashlib.sha1(f"spell|{norm}|duration_sec|".encode("utf-8")).hexdigest()[:16]
        fact = self.db.upsert_discovery_fact(
            fid,
            entity_type="spell",
            entity_name=norm.title(),
            field_name="duration_sec",
            fact_value=stats["mean"],
            summary=f"{norm} observed duration {stats['mean']}s (n={n}, min={stats['min']}s, max={stats['max']}s)",
            status=status,
            provenance="empirical_validated",
            confidence=conf,
            sample_count=n,
            clean_sample_count=n,
            mean_val=stats.get("mean"),
            variance_val=stats.get("variance"),
            stddev_val=stats.get("stddev"),
            uncertainty_low=stats.get("ci_low"),
            uncertainty_high=stats.get("ci_high"),
            context_conditions={"polarity": polarity, "last_level": char_level, "last_class": char_class},
        )
        return {"recorded": True, "affect": norm, "status": status, "stats": stats, "fact": fact}

    def get_verified_discovery_fact(
        self,
        entity_type: str,
        entity_name: str,
        field_name: str,
        *,
        context_key: str = "",
        include_piloted: bool = False,
    ) -> Optional[dict[str, Any]]:
        """Return strictly verified (`validated` / `context-dependent`) empirical facts,
        never conflating untested help claims or player_supplied reports."""
        rows = self.db.query_discovery_facts(
            entity_type=entity_type,
            entity_name=entity_name,
            field_name=field_name,
            validated_only=not include_piloted,
            limit=20,
        )
        if not rows:
            return None
        if context_key:
            for r in rows:
                if str(r.get("context_key") or "").lower() == context_key.lower():
                    return r
        for r in rows:
            if not r.get("context_key"):
                return r
        return rows[0]

    def get_discovery_guidance(
        self,
        *,
        entity_type: Optional[str] = None,
        entity_name: Optional[str] = None,
    ) -> dict[str, Any]:
        """Return verified empirical facts separated cleanly from untested help claims."""
        verified = self.db.query_discovery_facts(
            entity_type=entity_type,
            entity_name=entity_name,
            validated_only=True,
            limit=100,
        )
        untested = self.db.query_help_claims(
            entity_type=entity_type,
            entity_name=entity_name,
            verification_status="untested",
            limit=100,
        )
        contradictions = self.db.list_discovery_contradictions(
            entity_type=entity_type,
            entity_name=entity_name,
            status="open",
            limit=50,
        )
        return {
            "verified_facts": verified,
            "untested_claims": untested,
            "open_contradictions": contradictions,
        }

    def sync_from_cartobot_tables(self) -> dict[str, int]:
        """Project offline Cartobot web tables into WorldIntelligence strictly as unverified priors.

        Never overwrites empirical `live_observation` entries, filters AFK player rows via
        `is_non_mob_entity`, and guards Town of Blackmoor against false `danger` hazards.
        """
        from dod_bot_pkg.parser import is_non_mob_entity

        counts = {"areas": 0, "mobs": 0, "items": 0, "passages": 0}

        def _has_stronger_entry(category: str, name: str) -> bool:
            row = self.db.conn.execute(
                "SELECT provenance FROM world_knowledge WHERE category = ? AND LOWER(name) = LOWER(?) LIMIT 1",
                (category, name),
            ).fetchone()
            if not row:
                return False
            existing_rank = WORLD_INTEL_PROVENANCE_RANK.get(str(row["provenance"] or ""), 0)
            return existing_rank > WORLD_INTEL_PROVENANCE_RANK.get("map_inferred", 1)

        for ar in self.db.list_cartobot_areas():
            a_name = str(ar.get("area") or "").strip()
            if not a_name or _has_stronger_entry("area", a_name):
                continue
            danger_rooms = 0 if is_town_of_blackmoor(a_name) else int(ar.get("danger_rooms") or 0)
            self.db.upsert_world_knowledge(
                category="area",
                name=a_name,
                summary=f"Cartobot area #{ar.get('vnum_min')}-#{ar.get('vnum_max')} ({ar.get('room_count', 0)} rooms)",
                structured={
                    "vnum_min": ar.get("vnum_min"),
                    "vnum_max": ar.get("vnum_max"),
                    "room_count": ar.get("room_count", 0),
                    "unexplored_exits": ar.get("unexplored_exits", 0),
                    "danger_rooms": danger_rooms,
                    "status_text": ar.get("status_text") or "",
                    "cartobot_source": True,
                },
                source_topic="cartobot_web",
                provenance="map_inferred",
                confidence=0.45,
            )
            counts["areas"] += 1

        # Record room-level healer/no-fight landmarks cleanly
        for rm in self.db.list_cartobot_rooms():
            r_area = str(rm.get("area") or "").strip()
            flags = sanitize_cartobot_room_flags(r_area, str(rm.get("flags") or ""))
            if "healer" in flags.lower() and r_area:
                self.db.upsert_world_relationship(
                    "area",
                    r_area,
                    "has_healer_room",
                    "room",
                    f"#{rm['vnum']} {rm['name']}",
                    conditions={"vnum": rm["vnum"], "flags": flags},
                    source_topic="cartobot_web",
                    provenance="map_inferred",
                    confidence=0.45,
                )

        for mb in self.db.list_cartobot_mobs():
            mline = str(mb.get("mob_line") or "").strip()
            if not mline or is_non_mob_entity(mline) or _has_stronger_entry("mob", mline):
                continue
            self.db.upsert_world_knowledge(
                category="mob",
                name=mline,
                summary=f"Cartobot mob (lv~{mb.get('kill_level') or '?'}, wins={mb.get('wins', 0)})",
                structured={
                    "keyword": mb.get("keyword"),
                    "min_level": mb.get("kill_level"),
                    "wins": mb.get("wins", 0),
                    "flees": mb.get("flees", 0),
                    "deaths": mb.get("deaths", 0),
                    "guessed_areas": mb.get("guessed_areas") or [],
                    "cartobot_source": True,
                },
                source_topic="cartobot_web",
                provenance="map_inferred",
                confidence=0.42,
            )
            counts["mobs"] += 1

        for it in self.db.list_cartobot_items():
            iname = str(it.get("item_name") or "").strip()
            if not iname or _has_stronger_entry("item", iname):
                continue
            st_stats = dict(it.get("structured_stats") or {})
            self.db.upsert_world_knowledge(
                category="item",
                name=iname,
                summary=f"Cartobot item ({it.get('how_obtained') or 'observed'})",
                structured={
                    "how_obtained": it.get("how_obtained"),
                    "mob_source": it.get("mob_source"),
                    "area_name": it.get("area_name"),
                    "room_vnum": it.get("room_vnum"),
                    "price_copper": it.get("price_copper"),
                    "stats": st_stats,
                    "cartobot_source": True,
                },
                source_topic="cartobot_web",
                provenance="map_inferred",
                confidence=0.42,
            )
            if it.get("mob_source"):
                self.db.upsert_world_relationship(
                    "mob",
                    str(it["mob_source"]),
                    "drops_item",
                    "item",
                    iname,
                    conditions={"area": it.get("area_name"), "cartobot_source": True},
                    source_topic="cartobot_web",
                    provenance="map_inferred",
                    confidence=0.40,
                )
            counts["items"] += 1

        for ps in self.db.list_cartobot_passages():
            dest = str(ps.get("destination") or "").strip()
            if not dest:
                continue
            self.db.upsert_world_relationship(
                "travel_method",
                str(ps.get("npc_name") or "ferry"),
                "travels_to",
                "area",
                dest,
                conditions={"price": ps.get("price_text"), "from_vnum": ps.get("from_vnum"), "cartobot_source": True},
                source_topic="cartobot_web",
                provenance="map_inferred",
                confidence=0.45,
            )
            counts["passages"] += 1
        return counts

    def get_cartobot_priors(self, area_name: Optional[str] = None) -> dict[str, Any]:
        """Return offline-cached Cartobot world priors cleanly without network calls."""
        return get_cartobot_area_intelligence(self.db, area_name=area_name)

    def sync_to_knowledge_manager(
        self,
        knowledge: Optional[Any] = None,
        *,
        include_discovery_facts: bool = True,
        include_claims: bool = True,
    ) -> dict[str, int]:
        """Bidirectionally synchronize verified facts & documented claims between
        WorldIntelligenceEngine and KnowledgeManager while preserving provenance tiers."""
        from dod_bot_pkg.knowledge import KnowledgeManager

        km = knowledge if isinstance(knowledge, KnowledgeManager) else KnowledgeManager(self.db)
        facts_synced_to_km = 0
        claims_synced_to_km = 0
        claims_synced_to_wi = 0

        if include_discovery_facts:
            for df in self.db.query_discovery_facts(validated_only=True, limit=2000):
                ename = str(df.get("entity_name") or "").strip()
                etype = str(df.get("entity_type") or "mechanic").strip().lower()
                fname = str(df.get("field_name") or "value").strip().lower()
                summary = str(df.get("summary") or f"{ename}.{fname}={df.get('fact_value')}").strip()
                if not ename or not summary:
                    continue
                km.record_empirical_observation(
                    summary,
                    subject=ename,
                    domain=etype,
                    predicate=fname,
                    effects={"fact_value": df.get("fact_value"), "discovery_fact_id": df.get("fact_id")},
                    conditions=df.get("context_conditions") or {},
                    supports_claim=True,
                    corroborate_on_create=True,
                    source_entity=ename,
                    source_topic=f"discovery_fact:{df.get('fact_id')}",
                    details={"provenance": df.get("provenance"), "sample_count": df.get("sample_count")},
                )
                facts_synced_to_km += 1

        if include_claims:
            for hc in self.db.query_help_claims(limit=5000):
                ename = str(hc.get("entity_name") or hc.get("topic") or "").strip()
                etype = str(hc.get("entity_type") or "mechanic").strip().lower()
                pred = str(hc.get("predicate") or "mechanic_assertion").strip().lower()
                prov = str(hc.get("provenance") or "documented_help").strip().lower()
                ctext = str(hc.get("claim_text") or "").strip()
                if not ename or not ctext:
                    continue
                km.submit_player_claim(
                    ctext,
                    player_name=f"world_intel:{prov}",
                    subject=ename,
                    domain=etype,
                    predicate=pred,
                    source_topic=str(hc.get("topic") or ename),
                    effects=hc.get("structured") or {},
                    metadata={"knowledge_origin": "documented" if prov == "documented_help" else "inferred", "help_claim_id": hc.get("claim_id")},
                    is_ambiguous=(prov != "documented_help"),
                )
                claims_synced_to_km += 1

        # Also project KnowledgeManager corroborated empirical/experimental claims into WorldIntelligence facts
        for km_claim in self.db.query_knowledge_claims(
            include_inactive=False,
            include_evidence=False,
            limit=2000,
        ):
            src_type = str(km_claim.get("source_type") or "")
            ver_stat = str(km_claim.get("verification_status") or "")
            if src_type not in ("empirical", "experimental"):
                continue
            if ver_stat not in ("corroborated", "partially_supported") and not (km_claim.get("effects") or {}).get("recommended_avoid"):
                continue
            prov_target = "verified_mechanic" if ver_stat == "corroborated" else "live_observation"
            dom = str(km_claim.get("domain") or "mechanic")
            subj = str(km_claim.get("subject") or "").strip()
            pred = str(km_claim.get("predicate") or "assertion").strip()
            if not subj:
                continue
            self.record_fact(
                dom,
                subj,
                pred,
                km_claim.get("effects") or km_claim.get("claim_summary"),
                source=str(km_claim.get("source_table") or "knowledge_claims"),
                provenance=prov_target,
                confidence=float(km_claim.get("confidence") or 0.85),
            )
            claims_synced_to_wi += 1

        return {
            "discovery_facts_synced_to_km": facts_synced_to_km,
            "help_claims_synced_to_km": claims_synced_to_km,
            "empirical_claims_synced_to_wi": claims_synced_to_wi,
        }

    def query_unified_knowledge(
        self,
        entity_name: str,
        *,
        entity_type: Optional[str] = None,
        category: Optional[str] = None,
        class_name: Optional[str] = None,
        level: Optional[int] = None,
        knowledge: Optional[Any] = None,
    ) -> dict[str, Any]:
        """Unified query delegating to KnowledgeManager.query_unified_guidance with shared WorldIntelligence."""
        from dod_bot_pkg.knowledge import KnowledgeManager

        km = knowledge if isinstance(knowledge, KnowledgeManager) else KnowledgeManager(self.db)
        return km.query_unified_guidance(
            entity_name,
            domain=entity_type,
            entity_type=entity_type,
            category=category,
            class_name=class_name,
            level=level,
            world_intel=self,
        )



