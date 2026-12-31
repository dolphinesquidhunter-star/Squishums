"""Autonomous development-only fresh-character research and progression controller.

Reuses the existing direct Telnet Phase 1 research session (`DevTelnetResearchSession`)
and authoritative production subsystems under `dod_bot_pkg/` (`BotBrain`, `CommandGate`,
`WorldIntelligenceEngine`, `LiveIntelligenceEngine`, `TaskPlanner`, `BotOrchestrator`,
`WorldMapper`, `SkillsManager`, `EquipmentManager`, `QuestManager`, `HuntingManager`,
`CombatEngine`, `SurvivalPlanner`, `AreaLadderManager`, `AreaReadinessManager`,
`LearningEngine`, `BootstrapManager`, and `MasterCrawler`).

Strict architectural invariants:
- Operates ONLY in Phase 1 (`dev_research`) while `mudlet_gameplay_locked` is False.
- Never opens raw sockets or duplicates transport logic; every command routes through
  `DevTelnetResearchSession` / `BotBrain` managers and `CommandGate`, honoring `#botstop`.
- Never fabricates or stores synthetic/simulated responses as research evidence.
- Never promotes guesses or single observations to `verified_mechanic`; repeated
  confirming live observations with zero contradictions are required.
- Isolates all character-specific progression records by lowercase `char_key` while
  sharing verified world knowledge (`rooms`, `help_entry_archive`, `world_*`).
- Preserves the eventual transition to Mudlet-exclusive autonomous gameplay (Phase 2).
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import math
import re
import time
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from dod_bot_pkg.command_gate import FailedActionError
from dod_bot_pkg.db import VALID_RESEARCH_EVIDENCE_PROVENANCES, split_class_names
from dod_bot_pkg.dev_research import (
    DevTelnetResearchSession,
    ResearchTransportDisabledError,
)
from dod_bot_pkg.login import HILOREX_NEW_CHAR_RE
from dod_bot_pkg.mapper import parse_look_block, parse_where_area, synthetic_room_vnum
from dod_bot_pkg.parser import strip_ansi

logger = logging.getLogger(__name__)

CHARACTER_INIT_COMMANDS: tuple[str, ...] = (
    "score",
    "affected",
    "equipment",
    "inventory",
    "practice",
    "quests",
    "where",
    "look",
    "exits",
)

_NON_ACTIVE_PRACTICE_TYPES = frozenset({"weapon", "tongue", "trap"})
_PASSIVE_OR_STYLE_SKILLS = frozenset({
    "standard style",
    "aggressive style",
    "defensive style",
    "berserk style",
    "evasive style",
    "dodge",
    "parry",
    "dual wield",
    "second attack",
    "third attack",
    "fourth attack",
    "fifth attack",
    "shield block",
    "grip",
    "enhanced damage",
    "fast healing",
    "meditation",
    "trance",
})

CARDINAL_DIRECTIONS: tuple[str, ...] = (
    "north", "south", "east", "west", "up", "down",
    "northeast", "northwest", "southeast", "southwest",
)

_EXITS_LINE_RE = re.compile(r"\[?\bExits:\s*([^\]]+)\]?", re.IGNORECASE)
_XP_GAIN_RE = re.compile(
    r"(?:You receive|You gain)\s+(\d[\d,]*)\s+experience", re.IGNORECASE
)
_LEVEL_UP_RE = re.compile(
    r"(?:You have gained a level|You raise a level|Welcome to level\s+(\d+)|You advance to level\s+(\d+))",
    re.IGNORECASE,
)
_KILL_RE = re.compile(r"\bis DEAD!!", re.IGNORECASE)
_DEATH_RE = re.compile(
    r"(?:You have been KILLED!!|You died\.|As you die,)", re.IGNORECASE
)
_QUEST_COMPLETE_RE = re.compile(
    r"(?:Congratulations on completing your quest|You have completed (?:the|your) quest|quest complete)",
    re.IGNORECASE,
)
_TRAINER_HINT_RE = re.compile(
    r"\b(?:guildmaster|trainer|practice master|stands here ready to train|can train you)\b",
    re.IGNORECASE,
)
_SHOP_HINT_RE = re.compile(
    r"\b(?:shopkeeper|merchant|armorer|weaponsmith|blacksmith|healer|apothecary|sells|stands behind the counter)\b",
    re.IGNORECASE,
)
_QUEST_GIVER_HINT_RE = re.compile(
    r"\b(?:questmaster|quest master|clerk|bounty master|offers quests)\b",
    re.IGNORECASE,
)
_MOB_PRESENT_RE = re.compile(
    r"^\s*(.+?)\s+(?:is standing here|stands here|is here|wanders here|is resting here|is sleeping here|hovers here|lurks here|prowls here)\b",
    re.IGNORECASE,
)
_ITEM_GROUND_RE = re.compile(
    r"^\s*(.+?)\s+(?:lies here|is lying here|rests on the ground|sits here gathering dust|glints on the ground)\b",
    re.IGNORECASE,
)
_FAILURE_HINT_RE = re.compile(
    r"(?:Huh\?|What\?|Invalid Command(?:\.\.\.)?|Config which option\?|No help on|"
    r"You don't have enough|not enough (?:mana|move|movement|blood|energy)|"
    r"You lost your concentration|You fail(?:ed)? to|You can't do that|"
    r"You must be level|You must be standing|You don't know (?:how to|that)|"
    r"Alas, you cannot go that way|They aren't here|Nobody here|You see no|Nothing happens)",
    re.IGNORECASE,
)
_SCORE_LEVEL_RE = re.compile(r"\bLevel:\s*(\d+)", re.IGNORECASE)
_SCORE_RACE_RE = re.compile(r"\bRace:\s*([A-Za-z][A-Za-z' -]{0,24}?)(?:\s{2,}|\s+(?:Class|Level|Sex|Age|Align)|$)", re.IGNORECASE)
_SCORE_CLASS_RE = re.compile(r"\bClass(?:es)?:\s*([A-Za-z][A-Za-z/' -]{0,30}?)(?:\s{2,}|\s+(?:Level|Race|Sex|Age|Align)|$)", re.IGNORECASE)
_SCORE_TRAIN_RE = re.compile(r"\bTrains?(?:\s+sessions)?:\s*(\d+)", re.IGNORECASE)
_SCORE_PRAC_RE = re.compile(r"\bPracs?|Practices?(?:\s+sessions)?:\s*(\d+)", re.IGNORECASE)
_SCORE_PRAC_VAL_RE = re.compile(r"\b(?:Practices?|Pracs?)\s*(?:left|sessions)?\s*:\s*(\d+)", re.IGNORECASE)
_PRACTICE_ENTRY_RE = re.compile(r"([a-z][a-z' -]{1,22}?)\s+(\d{1,3})%", re.IGNORECASE)
_PRACTICE_LEFT_RE = re.compile(r"You have\s+(\d+)\s+practice sessions? left", re.IGNORECASE)
_EQUIP_SLOT_RE = re.compile(r"^\s*<([^>]+)>\s*(.+?)\s*$")
_INV_HEADER_RE = re.compile(r"^You are carrying:?\s*$", re.IGNORECASE)
_DAMAGE_IMMUNE_RE = re.compile(
    r"([A-Za-z' -]+?)\s+(?:is unaffected by|appears immune to|resists)\s+your\s+([A-Za-z' -]+)",
    re.IGNORECASE,
)
_COST_NUMBER_RE = re.compile(r"(-?\d+(?:\.\d+)?)")


@dataclass
class ProgressionObjective:
    """Single scored progression or research objective candidate."""

    kind: str
    target: str
    score: float
    rationale: str
    strategy_key: str
    area_name: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def level_band_for(level: int) -> str:
    """Group levels into 5-level bands across the 1–100 progression range."""
    lv = max(1, min(100, int(level or 1)))
    lo = ((lv - 1) // 5) * 5 + 1
    hi = min(100, lo + 4)
    return f"{lo}-{hi}"


def classify_evidence_tier(
    supporting: int,
    contradicting: int,
    inconclusive: int,
    *,
    min_confirmations: int = 3,
) -> tuple[str, str, float]:
    """Classify hypothesis evidence strength strictly from repeated live trials.

    Returns `(evidence_tier, status, confidence)`.
    Guarantees that 0 observations stay `'hypothesis'` and a single observation stays
    `'single_observation'` — guesses and one-off coincidences are NEVER promoted to
    `'verified_mechanic'`.
    """
    sup = max(0, int(supporting))
    con = max(0, int(contradicting))
    inc = max(0, int(inconclusive))
    req = max(2, int(min_confirmations))
    total_decisive = sup + con

    if total_decisive == 0:
        if inc > 0:
            return ("inconclusive", "inconclusive", 0.15)
        return ("hypothesis", "open", 0.0)

    if sup > 0 and con > 0:
        ratio = sup / total_decisive
        conf = round(max(0.15, min(0.55, abs(ratio - 0.5) + 0.25)), 3)
        return ("contradicted", "contradicted", conf)

    if con > 0 and sup == 0:
        if con >= req:
            conf = round(min(0.95, 0.72 + 0.06 * (con - req + 1)), 3)
            return ("refuted", "refuted", conf)
        conf = round(0.35 if con == 1 else min(0.68, 0.45 + 0.1 * con), 3)
        return ("contradicted", "testing", conf)

    # Pure supporting observations (con == 0, sup > 0)
    if sup == 1:
        return ("single_observation", "testing", 0.4)
    if sup < req:
        frac = sup / float(req)
        return ("repeated_observation", "testing", round(0.45 + 0.35 * frac, 3))
    conf = round(min(0.98, 0.86 + 0.03 * (sup - req)), 3)
    return ("verified_mechanic", "verified", conf)


def _normalize_fact_value(val: Any) -> str:
    return re.sub(r"\s+", " ", str(val if val is not None else "").strip().lower())


def detect_help_contradiction(
    entity_type: str,
    entity_name: str,
    field_name: str,
    documented_value: Any,
    observed_value: Any,
    *,
    documented_source: str = "help",
) -> Optional[dict[str, Any]]:
    """Return contradiction metadata when an actual observation disagrees with documented text."""
    doc_norm = _normalize_fact_value(documented_value)
    obs_norm = _normalize_fact_value(observed_value)
    if not doc_norm or not obs_norm:
        return None
    if doc_norm == obs_norm:
        return None
    # Numeric equivalence check (e.g. "20 mana" vs "20")
    doc_nums = _COST_NUMBER_RE.findall(doc_norm)
    obs_nums = _COST_NUMBER_RE.findall(obs_norm)
    if doc_nums and obs_nums and len(doc_nums) == 1 and len(obs_nums) == 1:
        try:
            if math.isclose(float(doc_nums[0]), float(obs_nums[0]), rel_tol=1e-4, abs_tol=1e-4):
                return None
        except ValueError:
            pass
    if doc_norm in obs_norm or obs_norm in doc_norm:
        return None
    return {
        "entity_type": str(entity_type),
        "entity_name": str(entity_name),
        "field_name": str(field_name),
        "documented_value": str(documented_value).strip(),
        "observed_value": str(observed_value).strip(),
        "documented_source": str(documented_source),
        "statement": (
            f"Observed {entity_type} '{entity_name}' {field_name}={observed_value!r} "
            f"differs from documented {documented_source} value {documented_value!r}."
        ),
    }


def compute_adaptive_strategy_score(
    attempts: int,
    successes: int,
    failures: int,
    deaths: int,
    avg_xp_per_min: float,
) -> float:
    """Score a strategy in [0.0, 1.5] using observed success rate, XP rate, and death risk."""
    att = max(0, int(attempts))
    if att == 0:
        return 0.62  # Mild optimism to try unexplored strategies
    suc = max(0, int(successes))
    fail = max(0, int(failures))
    dth = max(0, int(deaths))
    # Laplace-smoothed success rate avoids overreacting to 1 sample
    smoothed_rate = (suc + 1.0) / (att + 2.0)
    xp_term = math.tanh(max(0.0, float(avg_xp_per_min)) / 600.0) * 0.45
    fail_penalty = (fail / float(att)) * 0.25
    death_penalty = min(0.75, dth * 0.45)
    explore_bonus = 0.08 / math.sqrt(att)
    score = smoothed_rate * 0.72 + xp_term + explore_bonus - fail_penalty - death_penalty
    return round(max(0.0, min(1.5, score)), 4)


def _derive_mob_keyword(display_name: str) -> str:
    tokens = re.findall(r"[A-Za-z]{2,}", display_name.lower())
    stop = {"the", "a", "an", "of", "in", "on", "at", "with", "small", "large", "old", "young", "weak", "fierce"}
    meaningful = [t for t in tokens if t not in stop]
    return meaningful[-1] if meaningful else (tokens[-1] if tokens else "")


def extract_room_and_event_signals(plain_lines: list[str]) -> dict[str, Any]:
    """Extract structured signals from live plain lines while never mutating raw output."""
    exits: list[str] = []
    mobs: list[str] = []
    mob_keywords: list[str] = []
    items: list[str] = []
    roles: set[str] = set()
    failures: list[str] = []
    immunities: list[dict[str, str]] = []
    xp_gained = 0
    leveled_up = False
    new_level_hint: Optional[int] = None
    kills = 0
    died = False
    quest_completed = False
    unmatched_lines: list[str] = []

    for raw_line in plain_lines:
        line = str(raw_line or "").strip()
        if not line:
            continue
        matched = False
        m_ex = _EXITS_LINE_RE.search(line)
        if m_ex:
            matched = True
            for tok in re.findall(r"[a-zA-Z]+", m_ex.group(1).lower()):
                if tok in CARDINAL_DIRECTIONS and tok not in exits:
                    exits.append(tok)
        m_xp = _XP_GAIN_RE.search(line)
        if m_xp:
            matched = True
            xp_gained += int(m_xp.group(1).replace(",", ""))
        m_lv = _LEVEL_UP_RE.search(line)
        if m_lv:
            matched = True
            leveled_up = True
            lvl_str = m_lv.group(1) or m_lv.group(2)
            if lvl_str:
                new_level_hint = int(lvl_str)
        if _KILL_RE.search(line):
            matched = True
            kills += 1
        if _DEATH_RE.search(line):
            matched = True
            died = True
        if _QUEST_COMPLETE_RE.search(line):
            matched = True
            quest_completed = True
        if _TRAINER_HINT_RE.search(line):
            matched = True
            roles.add("trainer")
        if _SHOP_HINT_RE.search(line):
            matched = True
            roles.add("shop")
        if _QUEST_GIVER_HINT_RE.search(line):
            matched = True
            roles.add("quest_giver")
        m_imm = _DAMAGE_IMMUNE_RE.search(line)
        if m_imm:
            matched = True
            immunities.append({"mob": m_imm.group(1).strip(), "damage_or_skill": m_imm.group(2).strip()})
        if _FAILURE_HINT_RE.search(line):
            matched = True
            failures.append(line)
        m_mob = _MOB_PRESENT_RE.match(line)
        if m_mob and not line.lower().startswith("you "):
            matched = True
            mob_name = m_mob.group(1).strip()
            if mob_name and mob_name not in mobs:
                mobs.append(mob_name)
                kw = _derive_mob_keyword(mob_name)
                if kw and kw not in mob_keywords:
                    mob_keywords.append(kw)
        m_item = _ITEM_GROUND_RE.match(line)
        if m_item:
            matched = True
            it = m_item.group(1).strip()
            if it and it not in items:
                items.append(it)
        if not matched:
            unmatched_lines.append(line)

    return {
        "exits": exits,
        "mobs": mobs,
        "mob_keywords": mob_keywords,
        "items": items,
        "roles": sorted(roles),
        "failures": failures,
        "immunities": immunities,
        "xp_gained": xp_gained,
        "leveled_up": leveled_up,
        "new_level_hint": new_level_hint,
        "kills": kills,
        "died": died,
        "quest_completed": quest_completed,
        "unmatched_count": len(unmatched_lines),
    }


def _parse_score_fallback(plain_lines: list[str]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for line in plain_lines:
        s = line.strip()
        if not s:
            continue
        m = _SCORE_LEVEL_RE.search(s)
        if m and "level" not in out:
            out["level"] = int(m.group(1))
        m = _SCORE_RACE_RE.search(s)
        if m and "race" not in out:
            out["race"] = m.group(1).strip()
        m = _SCORE_CLASS_RE.search(s)
        if m and "class_name" not in out:
            out["class_name"] = m.group(1).strip()
        m = _SCORE_TRAIN_RE.search(s)
        if m and "train_points" not in out:
            out["train_points"] = int(m.group(1))
        m = _SCORE_PRAC_VAL_RE.search(s)
        if m and "practice_points" not in out:
            out["practice_points"] = int(m.group(1))
    return out


_PRACTICE_SECTION_MAP: dict[str, str] = {
    "spells": "Spell",
    "skills": "Skill",
    "weapons": "Weapon",
    "traps": "Trap",
    "tongues": "Tongue",
}


def _parse_practice_with_sections(plain_lines: list[str]) -> tuple[dict[str, int], dict[str, str], Optional[int]]:
    skills: dict[str, int] = {}
    skill_types: dict[str, str] = {}
    pracs_left: Optional[int] = None
    current_section: Optional[str] = None
    for raw_line in plain_lines:
        line = str(raw_line or "").strip()
        if not line:
            continue
        m_sec = re.match(r"^\[([A-Za-z ]+)\]$", line)
        if m_sec:
            sec_key = m_sec.group(1).strip().lower()
            if sec_key in _PRACTICE_SECTION_MAP:
                current_section = _PRACTICE_SECTION_MAP[sec_key]
            continue
        m_left = _PRACTICE_LEFT_RE.search(line)
        if m_left:
            pracs_left = int(m_left.group(1))
            continue
        for m in _PRACTICE_ENTRY_RE.finditer(line):
            name = re.sub(r"\s+", " ", m.group(1).strip().lower())
            if name and name not in ("hp", "mana", "move", "mv", "xp", "align"):
                skills[name] = int(m.group(2))
                if current_section:
                    skill_types[name] = current_section
    return skills, skill_types, pracs_left


def _parse_practice_fallback(plain_lines: list[str]) -> tuple[dict[str, int], Optional[int]]:
    skills, _types, pracs_left = _parse_practice_with_sections(plain_lines)
    return skills, pracs_left


def _parse_equipment_fallback(plain_lines: list[str]) -> list[dict[str, str]]:
    eq: list[dict[str, str]] = []
    for line in plain_lines:
        m = _EQUIP_SLOT_RE.match(line)
        if m:
            eq.append({"slot": m.group(1).strip(), "item": m.group(2).strip()})
    return eq


def _parse_inventory_fallback(plain_lines: list[str]) -> list[str]:
    items: list[str] = []
    seen_header = False
    for line in plain_lines:
        s = line.strip()
        if not s:
            continue
        if _INV_HEADER_RE.match(s):
            seen_header = True
            continue
        if s.lower().startswith("nothing"):
            return []
        if seen_header or not s.startswith("["):
            items.append(s)
    return items


def _is_on_cooldown(stat_row: Optional[dict[str, Any]], now_dt: datetime) -> bool:
    if not stat_row or not stat_row.get("cooldown_until_iso"):
        return False
    try:
        until = datetime.fromisoformat(str(stat_row["cooldown_until_iso"]).replace("Z", "+00:00"))
        if until.tzinfo is None:
            until = until.replace(tzinfo=timezone.utc)
        return now_dt < until
    except Exception:
        return False


def score_progression_candidates(
    assessment: dict[str, Any],
    *,
    recommendations: Optional[dict[str, Any]] = None,
    planner_task_name: str = "",
    planner_reason: str = "",
    strategy_stats: Optional[dict[str, dict[str, Any]]] = None,
    open_hypotheses: Optional[list[dict[str, Any]]] = None,
    untried_abilities: Optional[list[str]] = None,
    unexplored_exits: Optional[list[dict[str, Any]]] = None,
    huntable_targets: Optional[list[dict[str, Any]]] = None,
    eligible_quests: Optional[list[dict[str, Any]]] = None,
    upgrade_candidates: Optional[list[dict[str, Any]]] = None,
    trainer_available_here: bool = False,
    bootstrap_pending_step: Optional[str] = None,
    hlist_incomplete: bool = False,
    target_level: int = 100,
    now_dt: Optional[datetime] = None,
    ladder_eval: Optional[dict[str, Any]] = None,
    hunt_dest: Optional[dict[str, Any]] = None,
    frontier_path: Optional[list[tuple[str, str]]] = None,
    needs_restock: Optional[dict[str, Any]] = None,
    recent_failures: Optional[dict[str, int]] = None,
) -> list[ProgressionObjective]:
    """Deterministically rank achievable progression and research objectives."""
    now = now_dt or datetime.now(timezone.utc)
    stats_map = strategy_stats or {}
    recent_fail_map = recent_failures or {}
    area = str(assessment.get("current_area") or "unknown")
    level = int(assessment.get("level") or 1)
    hp_pct = float(assessment.get("hp_pct") if assessment.get("hp_pct") is not None else 1.0)
    res_pct = float(assessment.get("resource_pct") if assessment.get("resource_pct") is not None else 1.0)
    trains = int(assessment.get("train_points") or 0)
    pracs = int(assessment.get("practice_points") or 0)
    in_combat = bool(assessment.get("in_combat"))

    def _adjust(base: float, strat_key: str, *, fail_key: Optional[str] = None) -> tuple[float, str]:
        row = stats_map.get(strat_key)
        notes: list[str] = []
        val = float(base)
        if not row:
            notes.append("untried_strategy")
        elif _is_on_cooldown(row, now):
            val *= 0.25
            notes.append(f"cooldown_active(failures={row.get('failures', 0)})")
        else:
            mult = 0.65 + 0.55 * float(row.get("adaptive_score", 0.5))
            val *= mult
            notes.append(
                f"adaptive={row.get('adaptive_score', 0.5):.2f},sr={row.get('success_rate', 0.0):.2f},"
                f"xp/m={row.get('avg_xp_per_min', 0.0):.1f}"
            )
        r_fails = max(
            int(recent_fail_map.get(strat_key, 0)),
            int(recent_fail_map.get(fail_key, 0)) if fail_key else 0,
        )
        if r_fails > 0:
            val *= max(0.15, 0.55 ** min(4, r_fails))
            notes.append(f"recent_backoff={r_fails}")
        return round(val, 4), "; ".join(notes)

    candidates: list[ProgressionObjective] = []

    # 1. Immediate survival / recovery
    if (not in_combat) and (hp_pct < 0.60 or res_pct < 0.30):
        strat = f"survival_recover:{area.lower()}"
        sc, note = _adjust(1.25 if hp_pct < 0.40 else 0.98, strat, fail_key="survival_recover:recover_vitals")
        candidates.append(
            ProgressionObjective(
                kind="survival_recover",
                target="recover_vitals",
                score=sc,
                rationale=f"Low vitals (hp={hp_pct:.0%}, resource={res_pct:.0%}); {note}.",
                strategy_key=strat,
                area_name=area,
            )
        )

    # 2. Fresh-character bootstrap step if still pending
    if bootstrap_pending_step and level <= 5 and not in_combat:
        strat = f"bootstrap:{bootstrap_pending_step}"
        sc, note = _adjust(0.92, strat, fail_key=f"bootstrap:{bootstrap_pending_step}")
        candidates.append(
            ProgressionObjective(
                kind="bootstrap",
                target=str(bootstrap_pending_step),
                score=sc,
                rationale=f"Starter bootstrap step '{bootstrap_pending_step}' pending at level {level}; {note}.",
                strategy_key=strat,
                area_name=area,
            )
        )

    # 3. Equipment upgrade / restock if carried/reachable upgrade or deficit detected
    if upgrade_candidates and not in_combat:
        top_up = upgrade_candidates[0]
        item_name = str(top_up.get("name") or top_up.get("item_name") or top_up.get("keyword") or "carried_upgrade")
        strat = f"equipment_upgrade:{item_name.lower()[:32]}"
        sc, note = _adjust(0.90, strat, fail_key=f"equipment_upgrade:{item_name}")
        candidates.append(
            ProgressionObjective(
                kind="equipment_upgrade",
                target=item_name,
                score=sc,
                rationale=f"Equipping detected gear upgrade '{item_name}'; {note}.",
                strategy_key=strat,
                area_name=area,
                metadata={"item": top_up},
            )
        )
    elif needs_restock and not in_combat:
        strat = f"equipment_upgrade:restock:{area.lower()}"
        sc, note = _adjust(0.81, strat, fail_key="equipment_upgrade:restock_supplies")
        candidates.append(
            ProgressionObjective(
                kind="equipment_upgrade",
                target="restock_supplies",
                score=sc,
                rationale=f"Consumable restock deficit {sorted((needs_restock.get('deficits') or {}).keys())}; {note}.",
                strategy_key=strat,
                area_name=area,
                metadata={"restock": needs_restock},
            )
        )

    # 4. Training / practice when sessions exist
    if (trains > 0 or pracs > 0) and not in_combat:
        base = 0.89 if trainer_available_here else 0.78
        tgt_tr = "trainer_here" if trainer_available_here else "find_trainer"
        strat = f"train_practice:{area.lower()}"
        sc, note = _adjust(base, strat, fail_key=f"train_practice:{tgt_tr}")
        candidates.append(
            ProgressionObjective(
                kind="train_practice",
                target=tgt_tr,
                score=sc,
                rationale=f"Unspent trains={trains}, practices={pracs} (trainer_here={trainer_available_here}); {note}.",
                strategy_key=strat,
                area_name=area,
                metadata={"trains": trains, "practices": pracs, "trainer_here": trainer_available_here},
            )
        )

    # 5. Area ladder graduation (when level/XP/hr warrants switching away from current zone)
    should_graduate = bool(
        ladder_eval
        and ladder_eval.get("should_switch")
        and ladder_eval.get("recommended_area")
        and str(ladder_eval.get("recommended_area")).strip().lower() != area.lower()
    )
    if should_graduate and not in_combat:
        rec_area = str(ladder_eval["recommended_area"]).strip()
        strat = f"explore_map:graduate:{rec_area.lower()[:28]}"
        sc, note = _adjust(0.86, strat, fail_key=f"explore_map:{rec_area}")
        candidates.append(
            ProgressionObjective(
                kind="explore_map",
                target=rec_area,
                score=sc,
                rationale=f"AreaLadder graduation: {ladder_eval.get('reason')}; {note}.",
                strategy_key=strat,
                area_name=rec_area,
                metadata={"ladder_relocate": ladder_eval},
            )
        )

    # 6. Combat continuation, local room hunting, or traveling to best hunt room/zone
    if level < target_level:
        if in_combat:
            strat = f"hunt_xp:{area.lower()}:active_combat"
            candidates.append(
                ProgressionObjective(
                    kind="hunt_xp",
                    target="active_combat",
                    score=1.35,
                    rationale="Currently engaged in combat; delegate safely through CombatEngine/CommandGate.",
                    strategy_key=strat,
                    area_name=area,
                )
            )
        elif huntable_targets and hp_pct >= 0.65:
            top_mob = huntable_targets[0]
            mob_kw = str(top_mob.get("keyword") or top_mob.get("name") or "")
            strat = f"hunt_xp:{area.lower()}:{mob_kw.lower()[:24]}"
            base = 0.85 + min(0.08, float(top_mob.get("xp_bonus", 0.0)))
            sc, note = _adjust(base, strat, fail_key=f"hunt_xp:{mob_kw}")
            candidates.append(
                ProgressionObjective(
                    kind="hunt_xp",
                    target=mob_kw,
                    score=sc,
                    rationale=f"Viable hunt target '{top_mob.get('name', mob_kw)}' in {area} (level {level}/{target_level}); {note}.",
                    strategy_key=strat,
                    area_name=area,
                    metadata={"mob": top_mob},
                )
            )
        elif hunt_dest and hunt_dest.get("action") in ("move_to_mob_room", "relocate_zone") and hp_pct >= 0.65:
            dest_area = str(hunt_dest.get("area") or area)
            dest_label = str(hunt_dest.get("keyword") or hunt_dest.get("mob_name") or f"zone:{dest_area}")
            strat = f"hunt_xp:travel:{dest_area.lower()[:20]}:{dest_label.lower()[:16]}"
            base = 0.82 if hunt_dest.get("action") == "move_to_mob_room" else 0.77
            sc, note = _adjust(base, strat, fail_key=f"hunt_xp:{dest_label}")
            candidates.append(
                ProgressionObjective(
                    kind="hunt_xp",
                    target=dest_label,
                    score=sc,
                    rationale=f"Navigate to safe Lv {level} hunt target '{dest_label}' in {dest_area}; {note}.",
                    strategy_key=strat,
                    area_name=dest_area,
                    metadata={"hunt_dest": hunt_dest},
                )
            )

    # 7. Eligible or active quests
    if eligible_quests and not in_combat:
        q = eligible_quests[0]
        q_name = str(q.get("title") or q.get("name") or q.get("quest_id") or "eligible_quest")
        strat = f"quest:{q_name.lower()[:32]}"
        sc, note = _adjust(0.81, strat, fail_key=f"quest:{q_name}")
        candidates.append(
            ProgressionObjective(
                kind="quest",
                target=q_name,
                score=sc,
                rationale=f"Eligible quest '{q_name}' offers structured XP/gear reward; {note}.",
                strategy_key=strat,
                area_name=area,
                metadata={"quest": q},
            )
        )

    # 8. Unexplored room exits or BFS frontier navigation (escapes dead-end rooms)
    if unexplored_exits and not in_combat:
        ex = unexplored_exits[0]
        direction = str(ex.get("direction") or ex.get("target") or "explore")
        strat = f"explore_map:{area.lower()}:{direction.lower()}"
        sc, note = _adjust(0.77, strat, fail_key=f"explore_map:{direction}")
        candidates.append(
            ProgressionObjective(
                kind="explore_map",
                target=direction,
                score=sc,
                rationale=f"Unexplored exit/frontier '{direction}' in {area}; {note}.",
                strategy_key=strat,
                area_name=area,
                metadata={"exit": ex},
            )
        )
    elif frontier_path and not in_combat:
        strat = f"explore_map:{area.lower()}:frontier"
        sc, note = _adjust(0.75, strat, fail_key="explore_map:frontier")
        candidates.append(
            ProgressionObjective(
                kind="explore_map",
                target="frontier",
                score=sc,
                rationale=f"BFS flood-fill frontier ({len(frontier_path)} steps) to unexplored rooms; {note}.",
                strategy_key=strat,
                area_name=area,
                metadata={"frontier_path": frontier_path},
            )
        )

    # 9. Open research hypothesis requiring repeated live observations
    if open_hypotheses and not in_combat:
        hyp = open_hypotheses[0]
        hid = str(hyp.get("hypothesis_id") or "")
        strat = f"hypothesis_test:{hid}"
        sc, note = _adjust(0.74 if hyp.get("status") == "contradicted" else 0.70, strat, fail_key=f"hypothesis_test:{hid}")
        candidates.append(
            ProgressionObjective(
                kind="hypothesis_test",
                target=hid,
                score=sc,
                rationale=(
                    f"Gather live confirmation trial for hypothesis '{hid}' "
                    f"({hyp.get('evidence_tier')}, {hyp.get('supporting_count', 0)}/{hyp.get('min_confirmations', 3)}); {note}."
                ),
                strategy_key=strat,
                area_name=area,
                metadata={"hypothesis": hyp},
            )
        )

    # 10. Controlled experiment for untried class skill / spell / travel method
    if untried_abilities and not in_combat and res_pct >= 0.40:
        ab = str(untried_abilities[0])
        strat = f"ability_experiment:{ab.lower()[:28]}"
        sc, note = _adjust(0.69, strat, fail_key=f"ability_experiment:{ab}")
        candidates.append(
            ProgressionObjective(
                kind="ability_experiment",
                target=ab,
                score=sc,
                rationale=f"Character knows unverified ability '{ab}'; run controlled live trial; {note}.",
                strategy_key=strat,
                area_name=area,
                metadata={"ability": ab},
            )
        )

    # 11. Incremental HLIST archive crawl when corpus is incomplete
    if hlist_incomplete and not in_combat:
        strat = "hlist_crawl:incremental"
        sc, note = _adjust(0.66, strat, fail_key="hlist_crawl:hlist_batch")
        candidates.append(
            ProgressionObjective(
                kind="hlist_crawl",
                target="hlist_batch",
                score=sc,
                rationale=f"Archived HLIST corpus incomplete; fetch next resumable batch; {note}.",
                strategy_key=strat,
                area_name=area,
            )
        )

    # 12. WorldIntelligence recommended area discovery / travel
    rec_areas = (recommendations or {}).get("recommended_areas") or []
    if rec_areas and not in_combat:
        top_area = str(rec_areas[0].get("name") or rec_areas[0].get("area_name") or "").strip()
        if top_area and top_area.lower() != area.lower():
            strat = f"explore_map:area:{top_area.lower()[:28]}"
            sc, note = _adjust(0.64, strat, fail_key=f"explore_map:{top_area}")
            candidates.append(
                ProgressionObjective(
                    kind="explore_map",
                    target=top_area,
                    score=sc,
                    rationale=f"WorldIntelligence recommends area '{top_area}' for level {level}; {note}.",
                    strategy_key=strat,
                    area_name=top_area,
                    metadata={"recommended_area": rec_areas[0]},
                )
            )

    # 13. Fallback to authoritative production TaskPlanner / BotOrchestrator cycle
    strat_fb = f"orchestrator_step:{(planner_task_name or 'auto').lower()}"
    sc_fb, note_fb = _adjust(0.55, strat_fb, fail_key=f"orchestrator_step:{planner_task_name or 'auto'}")
    candidates.append(
        ProgressionObjective(
            kind="orchestrator_step",
            target=planner_task_name or "auto",
            score=sc_fb,
            rationale=f"Fallback to production planner/orchestrator ({planner_task_name or 'auto'}: {planner_reason}); {note_fb}.",
            strategy_key=strat_fb,
            area_name=area,
        )
    )

    candidates.sort(key=lambda c: (-c.score, c.kind, c.target))
    return candidates


def compare_class_race_profiles(
    profiles: list[dict[str, Any]],
    strategy_rows: list[dict[str, Any]],
) -> dict[str, Any]:
    """Compare isolated research characters grouped by class/race combination."""
    by_char_strats: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for row in strategy_rows:
        ck = str(row.get("char_key") or "").lower()
        class_race = str(row.get("class_race_key") or "").strip()
        by_char_strats.setdefault((ck, class_race), []).append(row)

    per_character: list[dict[str, Any]] = []
    groups: dict[str, list[dict[str, Any]]] = {}
    for p in profiles:
        ck = str(p.get("char_key") or "").lower()
        cls_name = str(p.get("class_name") or "unknown").strip() or "unknown"
        race_name = str(p.get("race") or "unknown").strip() or "unknown"
        combo = f"{race_name} / {cls_name}"
        cycles = max(0, int(p.get("cycles_completed") or 0))
        xp_total = int(p.get("total_xp_gained") or 0)
        kills = int(p.get("total_kills") or 0)
        deaths = int(p.get("total_deaths") or 0)
        char_strats = sorted(
            by_char_strats.get((ck, combo), []),
            key=lambda r: (-float(r.get("adaptive_score") or 0.0), -int(r.get("attempts") or 0)),
        )
        entry = {
            "char_key": ck,
            "char_name": p.get("char_name"),
            "class_name": cls_name,
            "race": race_name,
            "class_race_key": combo,
            "level": int(p.get("level") or 1),
            "target_level": int(p.get("target_level") or 100),
            "total_xp_gained": xp_total,
            "xp_per_cycle": round(xp_total / cycles, 2) if cycles > 0 else 0.0,
            "total_kills": kills,
            "total_deaths": deaths,
            "kill_death_ratio": round(kills / max(1, deaths), 2),
            "total_quests_completed": int(p.get("total_quests_completed") or 0),
            "rooms_discovered": int(p.get("rooms_discovered") or 0),
            "gear_score": float(p.get("gear_score") or 0.0),
            "skill_count": len(p.get("skills") or {}),
            "cycles_completed": cycles,
            "status": p.get("status"),
            "top_strategy": char_strats[0]["strategy_key"] if char_strats else None,
        }
        per_character.append(entry)
        groups.setdefault(combo, []).append(entry)

    by_class_race: list[dict[str, Any]] = []
    for combo, items in sorted(groups.items()):
        n = len(items)
        by_class_race.append(
            {
                "class_race_key": combo,
                "character_count": n,
                "characters": [i["char_name"] for i in items],
                "max_level": max(i["level"] for i in items),
                "avg_level": round(sum(i["level"] for i in items) / n, 2),
                "avg_xp_per_cycle": round(sum(i["xp_per_cycle"] for i in items) / n, 2),
                "total_xp_gained": sum(i["total_xp_gained"] for i in items),
                "total_deaths": sum(i["total_deaths"] for i in items),
                "avg_rooms_discovered": round(sum(i["rooms_discovered"] for i in items) / n, 2),
                "avg_gear_score": round(sum(i["gear_score"] for i in items) / n, 2),
            }
        )

    by_class_race.sort(key=lambda g: (-g["max_level"], -g["avg_xp_per_cycle"], g["class_race_key"]))
    return {
        "character_count": len(per_character),
        "characters": per_character,
        "by_class_race": by_class_race,
    }


def build_saved_progress_report(
    db: Any, char_name: Optional[str] = None, *, include_recent_steps: int = 10
) -> dict[str, Any]:
    """Build a persisted progress report for one or all saved research characters (no Telnet needed)."""
    if char_name:
        prof = db.get_research_character(char_name)
        if not prof:
            return {"found": False, "char_name": char_name}
        ck = prof["char_key"]
        hyps = db.list_research_hypotheses(char_key=ck, limit=100)
        class_race_key = f"{str(prof.get('race') or 'unknown').strip() or 'unknown'} / {str(prof.get('class_name') or 'unknown').strip() or 'unknown'}"
        strats = db.list_research_strategy_stats(char_key=ck, class_race_key=class_race_key, limit=50)
        steps = db.list_progression_steps(ck, limit=include_recent_steps)
        raw_obs = db.list_raw_research_observations(char_key=ck, limit=500)
        total_rooms = int(db.conn.execute("SELECT COUNT(*) AS c FROM rooms").fetchone()["c"])
        verified = [h for h in hyps if h.get("evidence_tier") == "verified_mechanic"]
        unresolved = [h for h in hyps if h.get("status") in ("open", "testing", "contradicted", "inconclusive")]
        contradictions = db.get_knowledge_contradictions(status="open", limit=50)
        hlist = db.get_hlist_completeness_report(include_missing_limit=10)
        return {
            "found": True,
            "character": {
                "char_name": prof["char_name"],
                "char_key": ck,
                "class_name": prof["class_name"],
                "race": prof["race"],
                "level": prof["level"],
                "target_level": prof["target_level"],
                "xp_cur": prof["xp_cur"],
                "xp_needed": prof["xp_needed"],
                "total_xp_gained": prof["total_xp_gained"],
                "total_kills": prof["total_kills"],
                "total_deaths": prof["total_deaths"],
                "total_quests_completed": prof["total_quests_completed"],
                "train_points": prof["train_points"],
                "practice_points": prof["practice_points"],
                "gear_score": prof["gear_score"],
                "status": prof["status"],
                "cycles_completed": prof["cycles_completed"],
                "total_commands_sent": prof["total_commands_sent"],
            },
            "current_objective": prof.get("current_objective") or "",
            "location": {
                "area": prof.get("current_area") or "",
                "room_key": prof.get("current_room_key") or "",
                "room_vnum": prof.get("current_room_vnum"),
            },
            "exploration_coverage": {
                "character_rooms_discovered": len(prof.get("explored_rooms") or []),
                "shared_known_rooms": total_rooms,
            },
            "quests": prof.get("active_quests") or [],
            "equipment": prof.get("equipment") or [],
            "learned_abilities": prof.get("skills") or {},
            "research_discoveries": {
                "verified_hypotheses_count": len(verified),
                "verified_hypotheses": verified[:15],
                "raw_observations_saved": len(raw_obs),
                "unused_raw_observations_retained": sum(1 for o in raw_obs if not o.get("used_for_decision")),
                "open_contradictions_count": len(contradictions),
                "hlist_acquired_count": hlist.get("acquired_count", 0),
                "hlist_expected_total": hlist.get("expected_total", 0),
            },
            "unresolved_hypotheses": unresolved[:20],
            "top_strategies": strats[:10],
            "lessons": (prof.get("lessons") or [])[-10:],
            "recent_steps": steps,
            "mudlet_gameplay_locked": bool(db.get_kv("mudlet_gameplay_locked", False)),
        }
    chars = db.list_research_characters(limit=100)
    return {
        "found": bool(chars),
        "characters": [build_saved_progress_report(db, c["char_name"], include_recent_steps=5) for c in chars],
        "comparison": compare_saved_characters(db),
    }


def compare_saved_characters(db: Any) -> dict[str, Any]:
    """Compare all persisted research characters without merging their isolated records."""
    return compare_class_race_profiles(
        db.list_research_characters(limit=100),
        db.list_research_strategy_stats(limit=500),
    )


class ResearchProgressionController:
    """Executes autonomous level 1->100 fresh-character research and progression in Phase 1."""

    def __init__(
        self,
        brain: Any,
        session: DevTelnetResearchSession,
        *,
        target_level: int = 100,
        hlist_batch_size: int = 5,
        default_min_confirmations: int = 3,
    ) -> None:
        self.brain = brain
        self.session = session
        self.target_level = max(2, min(100, int(target_level)))
        self.hlist_batch_size = max(1, int(hlist_batch_size))
        self.default_min_confirmations = max(2, int(default_min_confirmations))
        self._last_room_signals: dict[str, Any] = {}
        self._tested_abilities: set[str] = set()
        self._practice_skill_types: dict[str, str] = {}
        self._where_area_hint: Optional[str] = None
        self._prompt_retry_attempted: bool = False
        self._prompt_retry_room: str = ""
        self._recent_outcomes: list[tuple[str, str, str]] = []
        self._initialized: bool = False
        self._char_name_cache: str = ""
        self._blockers: list[str] = []

    @property
    def char_name(self) -> str:
        if self._char_name_cache:
            return self._char_name_cache
        sess = getattr(self.brain, "session", None)
        if sess and getattr(sess, "profile", None) and sess.profile.name:
            return str(sess.profile.name).strip()
        st = self.brain.db.get_character_state()
        return str(st.get("char_name") or "unknown").strip() or "unknown"

    @property
    def char_key(self) -> str:
        return self.char_name.strip().lower()

    def _assert_active_phase1(self) -> None:
        self.session._assert_research_allowed()
        if self.brain.kill_switch_active:
            raise FailedActionError("failed_action: kill switch (#botstop) active")
        if self.brain.is_mudlet_gameplay_locked() or self.brain.runtime_phase != "dev_research":
            raise ResearchTransportDisabledError(
                "Autonomous research progression is disabled outside Phase 1 dev_research mode."
            )
        if not self.session.is_authenticated:
            raise RuntimeError("Direct Telnet research session is not authenticated")

    async def _send_and_archive(
        self,
        command: str,
        *,
        category: str,
        used_for_decision: bool = True,
        cooldown_key: Optional[str] = None,
        respect_cooldown: bool = True,
    ) -> dict[str, Any]:
        """Issue one command through DevTelnetResearchSession -> CommandGate and archive verbatim output."""
        res = await self.session.send_research_command(
            command,
            cooldown_key=cooldown_key,
            respect_cooldown=respect_cooldown,
        )
        raw_lines = list(res.get("raw_lines") or [])
        plain_lines = list(res.get("plain_lines") or [])
        st = self.brain.db.get_character_state()
        signals = extract_room_and_event_signals(plain_lines) if plain_lines else {}
        if raw_lines:
            self.brain.db.record_raw_research_observation(
                self.char_name,
                session_id=self.session.session_id,
                category=category,
                command=command,
                raw_ansi="\n".join(raw_lines),
                plain_text="\n".join(plain_lines),
                room_key=str(st.get("room_key") or ""),
                room_vnum=st.get("room_vnum"),
                area_name=str(st.get("room_area") or ""),
                parsed_summary=signals,
                used_for_decision=used_for_decision,
                provenance="live_observation",
            )
            # Record any observed mob immunity relationships verbatim
            for imm in signals.get("immunities") or []:
                self.brain.db.upsert_world_relationship(
                    "mob",
                    imm["mob"],
                    "resists_or_immune",
                    "ability",
                    imm["damage_or_skill"],
                    source_topic=f"char:{self.char_key}",
                    provenance="live_observation",
                    confidence=0.75,
                )
        res["signals"] = signals
        return res

    def _sync_character_profile(
        self,
        *,
        extra_skills: Optional[dict[str, int]] = None,
        equipment: Optional[list[Any]] = None,
        inventory: Optional[list[Any]] = None,
        active_quests: Optional[list[Any]] = None,
        affects: Optional[list[Any]] = None,
        score_override: Optional[dict[str, Any]] = None,
        current_objective: Optional[str] = None,
        status: Optional[str] = None,
        add_xp: int = 0,
        add_kills: int = 0,
        add_deaths: int = 0,
        add_quests: int = 0,
        add_cycles: int = 0,
        add_commands: int = 0,
        lesson: Optional[str] = None,
    ) -> dict[str, Any]:
        st = self.brain.db.get_character_state()
        sc_ov = score_override or {}
        existing = self.brain.db.get_research_character(self.char_key) or {}
        merged_skills = dict(existing.get("skills") or {})
        if extra_skills:
            merged_skills.update(extra_skills)
        # Also pull practiced skills tracked by SkillsManager if available
        if hasattr(self.brain, "skills") and hasattr(self.brain.skills, "get_practiced_skills_for_character"):
            try:
                prac_res = self.brain.skills.get_practiced_skills_for_character(self.char_name)
                if isinstance(prac_res, dict):
                    for k, v in prac_res.items():
                        if isinstance(v, (int, float)):
                            merged_skills[str(k).lower()] = int(v)
                elif isinstance(prac_res, list):
                    for sk_row in prac_res:
                        if not isinstance(sk_row, dict):
                            continue
                        sk_nm = str(sk_row.get("name") or sk_row.get("skill_name") or "").strip().lower()
                        sk_pct = sk_row.get("current_pct")
                        if sk_nm and isinstance(sk_pct, (int, float)):
                            merged_skills[sk_nm] = int(sk_pct)
            except Exception:
                pass
        explored = set(existing.get("explored_rooms") or [])
        room_key = str(st.get("room_key") or existing.get("current_room_key") or "")
        if not room_key and st.get("room_vnum") is not None:
            room_key = f"vnum:{st['room_vnum']}"
        if room_key:
            explored.add(room_key)

        lessons = list(existing.get("lessons") or [])
        if lesson and (not lessons or lessons[-1] != lesson):
            lessons.append(lesson)

        stats = {
            k: st.get(k)
            for k in ("strength", "intelligence", "wisdom", "dexterity", "constitution", "charisma", "luck", "hitroll", "damroll", "armor", "alignment")
            if st.get(k) is not None
        }
        if not stats:
            stats = dict(existing.get("stats") or {})

        cls_name = str(sc_ov.get("class_name") or st.get("class_name") or existing.get("class_name") or "")
        race_name = str(sc_ov.get("race") or st.get("race") or existing.get("race") or "")
        level = int(sc_ov.get("level") or st.get("level") or existing.get("level") or 1)
        trains = int(sc_ov["train_points"] if "train_points" in sc_ov else (st.get("train_points") if st.get("train_points") is not None else existing.get("train_points", 0)))
        pracs = int(sc_ov["practice_points"] if "practice_points" in sc_ov else (st.get("practice_points") if st.get("practice_points") is not None else existing.get("practice_points", 0)))

        try:
            gear_score = float(self.brain.learning.compute_gear_score()) if hasattr(self.brain, "learning") else float(existing.get("gear_score") or 0.0)
        except Exception:
            gear_score = float(existing.get("gear_score") or 0.0)
        eq_list = equipment if equipment is not None else list(existing.get("equipment") or [])
        if gear_score == 0.0 and eq_list:
            gear_score = float(len(eq_list))

        capabilities = {
            "can_hunt": (st.get("hp_max") or 1) > 0,
            "known_skill_count": len(merged_skills),
            "known_skills": sorted(merged_skills.keys()),
            "equipped_slot_count": len(eq_list),
            "has_trains": trains > 0,
            "has_practices": pracs > 0,
            "resource_type": str(st.get("resource_type") or existing.get("resource_type") or "mana"),
        }

        prof = self.brain.db.upsert_research_character(
            self.char_name,
            class_name=cls_name,
            race=race_name,
            deity=str(st.get("deity") or existing.get("deity") or ""),
            level=level,
            target_level=self.target_level,
            xp_cur=int(st.get("xp_cur") if st.get("xp_cur") is not None else existing.get("xp_cur", 0)),
            xp_needed=int(st.get("xp_needed") if st.get("xp_needed") is not None else existing.get("xp_needed", 0)),
            total_xp_gained=int(existing.get("total_xp_gained") or 0) + max(0, int(add_xp)),
            total_kills=int(existing.get("total_kills") or 0) + max(0, int(add_kills)),
            total_deaths=int(existing.get("total_deaths") or 0) + max(0, int(add_deaths)),
            total_quests_completed=int(existing.get("total_quests_completed") or 0) + max(0, int(add_quests)),
            rooms_discovered=len(explored),
            gear_score=gear_score,
            current_area=str(st.get("room_area") or existing.get("current_area") or ""),
            current_room_key=room_key,
            current_room_vnum=st.get("room_vnum") if st.get("room_vnum") is not None else existing.get("current_room_vnum"),
            current_objective=current_objective if current_objective is not None else existing.get("current_objective", ""),
            hp_cur=st.get("hp_cur"),
            hp_max=st.get("hp_max"),
            resource_cur=st.get("resource_cur"),
            resource_max=st.get("resource_max"),
            resource_type=capabilities["resource_type"],
            mv_cur=st.get("mv_cur"),
            mv_max=st.get("mv_max"),
            train_points=trains,
            practice_points=pracs,
            total_copper=int(st.get("total_copper") or 0),
            stats=stats,
            skills=merged_skills,
            equipment=eq_list,
            inventory=inventory if inventory is not None else list(existing.get("inventory") or []),
            active_quests=active_quests if active_quests is not None else list(existing.get("active_quests") or []),
            affects=affects if affects is not None else list(existing.get("affects") or []),
            explored_rooms=sorted(explored),
            capabilities=capabilities,
            lessons=lessons,
            status=status,
            cycles_completed=int(existing.get("cycles_completed") or 0) + max(0, int(add_cycles)),
            total_commands_sent=int(existing.get("total_commands_sent") or 0) + max(0, int(add_commands)),
            last_session_id=self.session.session_id,
        )
        # Update class/race/skill/equipment world relationships using live evidence
        if cls_name and race_name:
            self.brain.db.upsert_world_relationship(
                "race", race_name, "observed_with_class", "class", cls_name,
                source_topic=f"char:{self.char_key}",
                provenance="live_observation",
                confidence=0.9,
            )
        if cls_name:
            for sk_name, pct in merged_skills.items():
                self.brain.db.upsert_world_relationship(
                    "class", cls_name, "has_skill", "skill", sk_name,
                    conditions={"observed_level": level, "proficiency_pct": pct},
                    source_topic=f"char:{self.char_key}",
                    provenance="live_observation",
                    confidence=0.85,
                )
            for eq_entry in eq_list:
                item_label = eq_entry.get("item") if isinstance(eq_entry, dict) else str(eq_entry)
                if item_label:
                    self.brain.db.upsert_world_relationship(
                        "class", cls_name, "can_equip", "item", item_label,
                        conditions={"slot": eq_entry.get("slot", "") if isinstance(eq_entry, dict) else "", "observed_level": level},
                        source_topic=f"char:{self.char_key}",
                        provenance="live_observation",
                        confidence=0.85,
                    )
        # Snapshot per-character isolated state for active character switching
        if hasattr(self.brain.db, "save_character_snapshot"):
            try:
                self.brain.db.save_character_snapshot(self.char_name)
            except Exception:
                pass
        return prof

    async def initialize_character(
        self,
        *,
        crawl_hlist_if_empty: bool = False,
        max_hlist_fetches: Optional[int] = None,
    ) -> dict[str, Any]:
        """Inspect the authenticated research character and initialize its isolated profile."""
        self._assert_active_phase1()
        self._char_name_cache = self.char_name
        score_ov: dict[str, Any] = {}
        skills_found: dict[str, int] = {}
        eq_found: list[Any] = []
        inv_found: list[Any] = []
        quests_found: list[Any] = []
        affects_found: list[Any] = []
        commands_run: list[str] = []

        for cmd in CHARACTER_INIT_COMMANDS:
            if self.brain.kill_switch_active or not self.session.is_authenticated:
                break
            try:
                res = await self._send_and_archive(
                    cmd,
                    category="inspection",
                    used_for_decision=True,
                    cooldown_key=f"dev_prog_init:{self.char_key}:{cmd}",
                    respect_cooldown=False,
                )
                commands_run.append(cmd)
            except FailedActionError as exc:
                self._blockers.append(f"init_blocked:{cmd}:{exc}")
                continue
            plain = list(res.get("plain_lines") or [])
            if cmd == "score":
                score_ov.update(_parse_score_fallback(plain))
            elif cmd == "practice":
                if hasattr(self.brain.skills, "parse_practice_output"):
                    try:
                        parsed_p = self.brain.skills.parse_practice_output(plain)
                        if isinstance(parsed_p, dict):
                            for k, v in (parsed_p.get("skills") or parsed_p).items():
                                if isinstance(v, (int, float)):
                                    skills_found[str(k).lower()] = int(v)
                    except Exception:
                        pass
                fb_skills, fb_types, pracs_left = _parse_practice_with_sections(plain)
                skills_found.update(fb_skills)
                self._practice_skill_types.update(fb_types)
                if pracs_left is not None:
                    score_ov["practice_points"] = pracs_left
            elif cmd == "equipment":
                eq_found = _parse_equipment_fallback(plain)
                if hasattr(self.brain.equipment, "parse_equipment_output") and plain:
                    try:
                        self.brain.equipment.parse_equipment_output(plain)
                    except Exception:
                        pass
            elif cmd == "inventory":
                inv_found = _parse_inventory_fallback(plain)
                if hasattr(self.brain.equipment, "parse_inventory_output") and plain:
                    try:
                        self.brain.equipment.parse_inventory_output(plain)
                    except Exception:
                        pass
            elif cmd == "quests":
                if hasattr(self.brain.quests, "parse_quests_output") and plain:
                    try:
                        parsed_q = self.brain.quests.parse_quests_output(plain)
                        if isinstance(parsed_q, list):
                            quests_found = [
                                {
                                    "title": q.name,
                                    "name": q.name,
                                    "area": q.target_area,
                                    "status": q.status,
                                    "objective_type": q.objective_type,
                                    "target_mob": q.target_mob,
                                }
                                if hasattr(q, "name")
                                else q
                                for q in parsed_q
                            ]
                    except Exception:
                        pass
                if not quests_found:
                    quests_found = [
                        l.strip()
                        for l in plain
                        if l.strip()
                        and "no active quest" not in l.lower()
                        and not l.strip().startswith("[")
                        and not re.match(r"^[-=+*~_| ]+$", l.strip())
                        and not re.match(
                            r"^Quest\s+Name\s*\|\s*Area(?:\s*\|\s*Complete(?:d)?)?\s*$",
                            l.strip(),
                            re.IGNORECASE,
                        )
                    ]
            elif cmd in ("affected", "affects"):
                unknown_cmd = any(l.strip().lower() in ("what?", "huh?", "invalid command...", "invalid command") for l in plain if l.strip())
                if cmd == "affected" and unknown_cmd:
                    try:
                        res = await self._send_and_archive(
                            "affects",
                            category="inspection",
                            used_for_decision=True,
                            cooldown_key=f"dev_prog_init:{self.char_key}:affects_fallback",
                            respect_cooldown=False,
                        )
                        plain = list(res.get("plain_lines") or [])
                        commands_run.append("affects")
                        if not any(l.strip().lower() in ("what?", "huh?") for l in plain if l.strip()):
                            self.brain.db.set_kv("preferred_affects_command", "affects")
                    except FailedActionError:
                        plain = []
                elif cmd == "affected" and not unknown_cmd and plain:
                    self.brain.db.set_kv("preferred_affects_command", "affected")
                if hasattr(self.brain.combat, "parse_affects_output") and plain:
                    try:
                        parsed_a = self.brain.combat.parse_affects_output(plain)
                        if isinstance(parsed_a, (list, set)):
                            affects_found = sorted(str(x) for x in parsed_a)
                        elif isinstance(parsed_a, dict):
                            combined = [
                                *(parsed_a.get("buffs") or []),
                                *(parsed_a.get("debuffs") or []),
                            ]
                            affects_found = sorted(dict.fromkeys(str(x) for x in combined if str(x).strip()))
                    except Exception:
                        pass
            elif cmd == "where":
                area_name = parse_where_area(plain)
                if area_name:
                    self._where_area_hint = area_name
                    self.brain.db.update_character_vitals(room_area=area_name)
                    self.brain.db.mark_command_help_verified("where", verified=True, help_keyword="WHERE")
            elif cmd == "look":
                self._last_room_signals = dict(res.get("signals") or {})
                await self._handle_hilorex_if_pending(plain)
                self._sync_room_from_lines(
                    plain,
                    raw_lines=list(res.get("raw_lines") or []),
                    fallback_area=self._where_area_hint,
                )
            elif cmd == "exits":
                ex_sig = extract_room_and_event_signals(plain)
                if ex_sig.get("exits"):
                    cur_ex = list(self._last_room_signals.get("exits") or [])
                    for d in ex_sig["exits"]:
                        if d not in cur_ex:
                            cur_ex.append(d)
                    self._last_room_signals["exits"] = cur_ex

        # Sync archived HLIST & structured world knowledge before planning
        if hasattr(self.brain, "world_intel"):
            hlist_rep = self.brain.db.get_hlist_completeness_report(include_missing_limit=5)
            if crawl_hlist_if_empty and int(hlist_rep.get("acquired_count") or 0) == 0:
                await self.session.run_hlist_crawl(max_fetches=max_hlist_fetches)
            self.brain.world_intel.index_all_help_topics(incremental=True)
            self.brain.world_intel.ingest_structured_tables()
            self.brain.world_intel.reconcile_maps_with_live_rooms()

        # Ensure class `slist` tables are synced for single or multi-class characters
        st_cur = self.brain.db.get_character_state()
        cls_raw = str(score_ov.get("class_name") or st_cur.get("class_name") or "").strip()
        if cls_raw and hasattr(self.brain, "skills") and hasattr(self.brain.skills, "sync_slist_for_character"):
            for cls_part in split_class_names(cls_raw) or [cls_raw]:
                if not self.brain.db.get_unlocked_skills(cls_part, 100):
                    try:
                        await self.brain.skills.sync_slist_for_character(class_name=cls_part)
                    except Exception:
                        pass

        # Expand AreaLadder across Lv 1..100 from WorldIntelligence/areas metadata
        if hasattr(self.brain, "ladder") and hasattr(self.brain.ladder, "sync_area_ladder_from_world_knowledge"):
            try:
                self.brain.ladder.sync_area_ladder_from_world_knowledge(max_target_level=self.target_level)
            except Exception:
                pass

        # Re-verify bot prompts if unset or poisoned by tutorial banner while outside starter intro rooms
        st_prm = self.brain.db.get_character_state()
        cur_title_low = str(st_prm.get("room_title") or "").strip().lower()
        orig_p = str(self.brain.db.get_kv("prompt_original") or "").strip()
        if (
            (int(st_prm.get("prompt_verified") or 0) == 0 or "type help start" in orig_p.lower())
            and cur_title_low
            and cur_title_low not in ("an unsettling journey", "hilorex's library")
            and hasattr(self.brain, "prompt_manager")
        ):
            try:
                if "type help start" in orig_p.lower():
                    self.brain.db.set_kv("prompt_original", None)
                    self.brain.db.update_character_vitals(prompt_verified=0)
                await self.brain.prompt_manager.verify_and_enable_bot_prompts()
            except Exception:
                pass

        prof = self._sync_character_profile(
            extra_skills=skills_found,
            equipment=eq_found,
            inventory=inv_found,
            active_quests=quests_found,
            affects=affects_found,
            score_override=score_ov,
            current_objective="initialized",
            status="initialized",
            add_commands=len(commands_run),
        )
        # Restore already-tested abilities for this character across restarts
        prev_steps = self.brain.db.list_progression_steps(self.char_key, limit=250)
        for st_row in prev_steps:
            if st_row.get("objective_kind") == "ability_experiment" and st_row.get("objective_target"):
                self._tested_abilities.add(str(st_row["objective_target"]).lower())
        self._initialized = True
        return {
            "initialized": True,
            "char_name": prof["char_name"],
            "commands_executed": commands_run,
            "profile": prof,
            "assessment": self.assess_character(),
        }

    def assess_character(self) -> dict[str, Any]:
        """Produce a unified snapshot of character stats, vitals, skills, gear, and world context."""
        st = self.brain.db.get_character_state()
        prof = self.brain.db.get_research_character(self.char_key) or {}
        hp_cur = st.get("hp_cur") if st.get("hp_cur") is not None else prof.get("hp_cur")
        hp_max = st.get("hp_max") if st.get("hp_max") is not None else prof.get("hp_max")
        res_cur = st.get("resource_cur") if st.get("resource_cur") is not None else prof.get("resource_cur")
        res_max = st.get("resource_max") if st.get("resource_max") is not None else prof.get("resource_max")
        hp_pct = (float(hp_cur) / float(hp_max)) if (hp_cur is not None and hp_max and hp_max > 0) else 1.0
        res_pct = (float(res_cur) / float(res_max)) if (res_cur is not None and res_max and res_max > 0) else 1.0
        level = int(prof.get("level") or st.get("level") or 1)
        cls_name = str(prof.get("class_name") or st.get("class_name") or "")
        race_name = str(prof.get("race") or st.get("race") or "")
        skills_map = dict(prof.get("skills") or {})
        eq_list = list(prof.get("equipment") or [])
        equipped_names = {
            (e.get("item") if isinstance(e, dict) else str(e))
            for e in eq_list
            if (e.get("item") if isinstance(e, dict) else str(e))
        }
        recs: dict[str, Any] = {}
        if hasattr(self.brain, "world_intel"):
            try:
                recs = self.brain.world_intel.recommend_for_character(
                    level=level,
                    classes=split_class_names(cls_name) or ["adventurer"],
                    known_skills=set(skills_map.keys()),
                    equipped_items=equipped_names,
                    hp_max=hp_max,
                    current_area=str(st.get("room_area") or prof.get("current_area") or "") or None,
                )
            except Exception:
                recs = {}
        hlist = self.brain.db.get_hlist_completeness_report(include_missing_limit=5)
        return {
            "char_name": self.char_name,
            "char_key": self.char_key,
            "class_name": cls_name,
            "race": race_name,
            "class_race_key": f"{race_name or 'unknown'} / {cls_name or 'unknown'}",
            "level": level,
            "level_band": level_band_for(level),
            "target_level": self.target_level,
            "xp_cur": int(st.get("xp_cur") if st.get("xp_cur") is not None else prof.get("xp_cur", 0)),
            "xp_needed": int(st.get("xp_needed") if st.get("xp_needed") is not None else prof.get("xp_needed", 0)),
            "hp_cur": hp_cur,
            "hp_max": hp_max,
            "hp_pct": round(max(0.0, min(1.0, hp_pct)), 3),
            "resource_cur": res_cur,
            "resource_max": res_max,
            "resource_pct": round(max(0.0, min(1.0, res_pct)), 3),
            "resource_type": str(st.get("resource_type") or prof.get("resource_type") or "mana"),
            "mv_cur": st.get("mv_cur") if st.get("mv_cur") is not None else prof.get("mv_cur"),
            "mv_max": st.get("mv_max") if st.get("mv_max") is not None else prof.get("mv_max"),
            "in_combat": bool(st.get("in_combat")),
            "train_points": int(prof.get("train_points") if prof.get("train_points") is not None else st.get("train_points", 0)),
            "practice_points": int(prof.get("practice_points") if prof.get("practice_points") is not None else st.get("practice_points", 0)),
            "current_area": str(st.get("room_area") or prof.get("current_area") or ""),
            "current_room_key": str(st.get("room_key") or prof.get("current_room_key") or ""),
            "current_room_vnum": st.get("room_vnum") if st.get("room_vnum") is not None else prof.get("current_room_vnum"),
            "skills": skills_map,
            "equipment": eq_list,
            "inventory": list(prof.get("inventory") or []),
            "active_quests": list(prof.get("active_quests") or []),
            "affects": list(prof.get("affects") or []),
            "explored_rooms": list(prof.get("explored_rooms") or []),
            "gear_score": float(prof.get("gear_score") or 0.0),
            "world_recommendations": recs,
            "hlist_completeness": hlist,
        }

    def _gather_unexplored_exits(self, assessment: dict[str, Any]) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        explored = set(assessment.get("explored_rooms") or [])
        cur_rk = assessment.get("current_room_key") or ""
        if cur_rk:
            rows = self.brain.db.get_room_exits(cur_rk)
            known_dirs: set[str] = set()
            for r in rows:
                d = str(r["direction"]).lower()
                known_dirs.add(d)
                to_rk = str(r["to_room_key"] or "")
                if not to_rk or to_rk not in explored:
                    out.append({"direction": d, "to_room_key": to_rk, "source": "db_exits"})
            for d in self._last_room_signals.get("exits") or []:
                if d.lower() not in known_dirs:
                    out.append({"direction": d.lower(), "to_room_key": "", "source": "live_look"})
        else:
            for d in self._last_room_signals.get("exits") or []:
                out.append({"direction": d.lower(), "to_room_key": "", "source": "live_look"})
        return out

    def _gather_huntable_targets(self) -> list[dict[str, Any]]:
        targets: list[dict[str, Any]] = []
        st = self.brain.db.get_character_state()
        for mob_name in self._last_room_signals.get("mobs") or []:
            if hasattr(self.brain, "knat_survey") and self.brain.knat_survey.is_guard_mob(mob_name):
                continue
            if _TRAINER_HINT_RE.search(mob_name) or _SHOP_HINT_RE.search(mob_name) or _QUEST_GIVER_HINT_RE.search(mob_name):
                continue
            if hasattr(self.brain, "hunting"):
                excl = self.brain.hunting.is_excluded_mob(mob_name, st, room_key=st.get("room_key"))
                is_excl = bool(excl[0]) if isinstance(excl, tuple) else bool(excl)
                if is_excl:
                    continue
            kw = _derive_mob_keyword(mob_name)
            if kw:
                targets.append({"name": mob_name, "keyword": kw, "xp_bonus": 0.0})
        return targets

    def _gather_upgrade_candidates(self, assessment: dict[str, Any]) -> list[dict[str, Any]]:
        eq_text = " ".join(
            str(e.get("item") if isinstance(e, dict) else e).lower()
            for e in (assessment.get("equipment") or [])
        )
        upgrades: list[dict[str, Any]] = []
        gear_words = ("sword", "dagger", "mace", "axe", "staff", "shield", "helm", "armor", "vest", "boots", "gloves", "ring", "cloak", "blade")
        for inv_item in assessment.get("inventory") or []:
            low = str(inv_item).lower()
            if any(w in low for w in gear_words) and low not in eq_text:
                kw = _derive_mob_keyword(str(inv_item))
                if kw:
                    upgrades.append({"name": str(inv_item), "keyword": kw})
        return upgrades

    def rank_objectives(self, assessment: Optional[dict[str, Any]] = None) -> list[ProgressionObjective]:
        """Rank all candidate progression and research objectives using live + learned state."""
        a = assessment or self.assess_character()
        strat_rows = self.brain.db.list_research_strategy_stats(
            char_key=self.char_key,
            class_race_key=str(a.get("class_race_key") or ""),
            level_band=a["level_band"],
            limit=200,
        )
        strat_map = {str(r["strategy_key"]): r for r in strat_rows}
        open_hyps = [
            h for h in self.brain.db.list_research_hypotheses(char_key=self.char_key, limit=50)
            if h.get("status") in ("open", "testing", "contradicted") and (h.get("test_commands") or [])
        ]
        if hasattr(self.brain.db, "list_mechanic_hypotheses"):
            try:
                seen_hids = {str(h.get("hypothesis_id") or "") for h in open_hyps}
                for mh in self.brain.db.list_mechanic_hypotheses(limit=40):
                    if mh.get("status") not in ("untested", "piloted"):
                        continue
                    mhid = str(mh.get("hypothesis_id") or "")
                    if mhid in seen_hids:
                        continue
                    prot = self.brain.db.get_experiment_protocol("prot_" + mhid)
                    t_cmds = list((prot or {}).get("treatment_commands") or [])
                    if not t_cmds:
                        continue
                    open_hyps.append(
                        {
                            "hypothesis_id": mhid,
                            "entity_type": mh.get("entity_type"),
                            "entity_name": mh.get("entity_name"),
                            "field_name": mh.get("field_name"),
                            "statement": mh.get("statement"),
                            "expected_value": mh.get("expected_observation") or "",
                            "test_commands": t_cmds,
                            "control_commands": list((prot or {}).get("control_commands") or []),
                            "status": mh.get("status"),
                            "is_mechanic_hypothesis": True,
                        }
                    )
            except Exception:
                pass
        skill_types_db: dict[str, str] = {}
        try:
            for srow in self.brain.db.conn.execute(
                "SELECT skill_name, skill_type FROM character_skills WHERE LOWER(char_name) = LOWER(?)",
                (self.char_name,),
            ).fetchall():
                skill_types_db[str(srow["skill_name"]).strip().lower()] = str(srow["skill_type"] or "").strip().lower()
        except Exception:
            pass
        untried = []
        for sk in sorted((a.get("skills") or {}).keys()):
            sk_low = sk.lower()
            if sk_low in self._tested_abilities:
                continue
            sk_type = self._practice_skill_types.get(sk_low, "").lower() or skill_types_db.get(sk_low, "")
            if sk_type in _NON_ACTIVE_PRACTICE_TYPES:
                continue
            if sk_low in _PASSIVE_OR_STYLE_SKILLS or sk_low.endswith(" style"):
                continue
            untried.append(sk)
        planner_task_name = ""
        planner_reason = ""
        try:
            pt = self.brain.planner.plan_next_task(self.brain.db.get_character_state())
            planner_task_name = str(getattr(pt, "name", "") or "")
            planner_reason = str(getattr(pt, "reason", "") or "")
        except Exception:
            pass
        bootstrap_step: Optional[str] = None
        try:
            st = self.brain.db.get_character_state()
            if hasattr(self.brain, "bootstrap") and self.brain.bootstrap.should_run(st):
                bootstrap_step = self.brain.bootstrap.next_pending_step()
        except Exception:
            pass
        hlist = a.get("hlist_completeness") or {}
        hlist_incomplete = (not bool(hlist.get("is_complete"))) and (int(hlist.get("expected_total") or 0) > 0)
        roles = set(self._last_room_signals.get("roles") or [])
        st = self.brain.db.get_character_state()
        trainer_here = "trainer" in roles
        if not trainer_here and st.get("room_key") and hasattr(self.brain, "skills"):
            try:
                cur_mobs = self.brain.db.conn.execute(
                    "SELECT mob_name FROM mob_spawns WHERE room_key = ? AND state IN ('confirmed_present','respawn_confirmed')",
                    (st["room_key"],),
                ).fetchall()
                if any(_TRAINER_HINT_RE.search(str(r["mob_name"] or "")) or "guildmaster" in str(r["mob_name"] or "").lower() or "trainer" in str(r["mob_name"] or "").lower() for r in cur_mobs):
                    trainer_here = True
            except Exception:
                pass

        eligible_quests: list[dict[str, Any]] = []
        if "quest_giver" in roles:
            eligible_quests.append({"title": "local_quest_giver", "source": "live_room"})
        elif hasattr(self.brain, "quests"):
            try:
                nq = self.brain.quests.get_next_eligible_quest(st)
                if isinstance(nq, dict):
                    eligible_quests.append(nq)
            except Exception:
                pass
        if not eligible_quests and (a.get("active_quests") or []):
            q0 = a["active_quests"][0]
            qtitle = q0.get("title") or q0.get("name") if isinstance(q0, dict) else str(q0)
            if qtitle:
                eligible_quests.append({"title": qtitle, "source": "active_quests"})

        upgrades = self._gather_upgrade_candidates(a)
        if not upgrades and hasattr(self.brain, "equipment") and hasattr(self.brain.equipment, "find_reachable_gear_upgrade"):
            try:
                reach_u = self.brain.equipment.find_reachable_gear_upgrade(
                    st,
                    mapper=getattr(self.brain, "mapper", None),
                    supplies=getattr(self.brain, "supplies", None),
                )
                if isinstance(reach_u, dict):
                    upgrades.append({"reachable_upgrade": reach_u, **reach_u})
            except Exception:
                pass

        needs_restock = None
        if hasattr(self.brain, "supplies") and hasattr(self.brain.supplies, "needs_restock"):
            try:
                needs_restock = self.brain.supplies.needs_restock()
            except Exception:
                needs_restock = None

        ladder_eval = None
        if hasattr(self.brain, "ladder") and hasattr(self.brain.ladder, "evaluate_area_progression"):
            try:
                ladder_eval = self.brain.ladder.evaluate_area_progression(
                    st,
                    learning=getattr(self.brain, "learning", None),
                    area_readiness=getattr(self.brain, "area_readiness", None),
                )
            except Exception:
                ladder_eval = None

        hunt_dest = None
        if hasattr(self.brain, "hunting") and hasattr(self.brain.hunting, "find_best_hunting_zone_or_room"):
            try:
                hunt_dest = self.brain.hunting.find_best_hunting_zone_or_room(st)
            except Exception:
                hunt_dest = None

        unexplored_ex = self._gather_unexplored_exits(a)
        frontier_path = None
        if not unexplored_ex and hasattr(self.brain, "mapper") and hasattr(self.brain.mapper, "find_flood_fill_frontier"):
            try:
                frontier_path = self.brain.mapper.find_flood_fill_frontier(st.get("room_key"))
            except Exception:
                frontier_path = None

        recent_failures: dict[str, int] = {}
        for rk_kind, rk_tgt, rk_out in reversed(self._recent_outcomes[-12:]):
            fkey = f"{rk_kind}:{rk_tgt}"
            if rk_out in ("failed", "blocked", "no_change"):
                recent_failures[fkey] = recent_failures.get(fkey, 0) + 1
            elif rk_out == "succeeded":
                recent_failures.setdefault(fkey, 0)

        return score_progression_candidates(
            a,
            recommendations=a.get("world_recommendations"),
            planner_task_name=planner_task_name,
            planner_reason=planner_reason,
            strategy_stats=strat_map,
            open_hypotheses=open_hyps,
            untried_abilities=untried,
            unexplored_exits=unexplored_ex,
            huntable_targets=self._gather_huntable_targets(),
            eligible_quests=eligible_quests,
            upgrade_candidates=upgrades,
            trainer_available_here=trainer_here,
            bootstrap_pending_step=bootstrap_step,
            hlist_incomplete=hlist_incomplete,
            target_level=self.target_level,
            ladder_eval=ladder_eval,
            hunt_dest=hunt_dest,
            frontier_path=frontier_path,
            needs_restock=needs_restock,
            recent_failures=recent_failures,
        )

    def select_next_objective(self, assessment: Optional[dict[str, Any]] = None) -> ProgressionObjective:
        return self.rank_objectives(assessment)[0]

    # ── Hypotheses, contradiction detection, and evidence classification ──────

    def register_hypothesis(
        self,
        *,
        entity_type: str,
        entity_name: str,
        field_name: str,
        statement: str,
        expected_value: str = "",
        documented_value: str = "",
        documented_source: str = "",
        test_commands: Optional[list[str]] = None,
        min_confirmations: Optional[int] = None,
        contradiction_id: Optional[int] = None,
        uncertainty_notes: str = "",
        hypothesis_id: Optional[str] = None,
    ) -> dict[str, Any]:
        """Create or retrieve an unresolved research hypothesis (never starts as verified)."""
        hid = hypothesis_id or "hyp_" + hashlib.sha1(
            f"{entity_type.lower()}:{entity_name.lower()}:{field_name.lower()}".encode("utf-8")
        ).hexdigest()[:12]
        existing = self.brain.db.get_research_hypothesis(hid)
        if existing:
            return existing
        return self.brain.db.upsert_research_hypothesis(
            hid,
            char_key=self.char_key,
            entity_type=entity_type,
            entity_name=entity_name,
            field_name=field_name,
            statement=statement,
            expected_value=expected_value,
            documented_value=documented_value,
            documented_source=documented_source,
            test_commands=list(test_commands or []),
            evidence_tier="hypothesis",
            supporting_count=0,
            contradicting_count=0,
            inconclusive_count=0,
            min_confirmations=max(2, int(min_confirmations or self.default_min_confirmations)),
            confidence=0.0,
            observations=[],
            contradiction_id=contradiction_id,
            uncertainty_notes=uncertainty_notes or "Awaiting repeated live server trials.",
            status="open",
        )

    def record_hypothesis_observation(
        self,
        hypothesis_id: str,
        *,
        verdict: str,
        observed_value: str,
        raw_lines: list[str],
        provenance: str = "live_observation",
        notes: str = "",
    ) -> dict[str, Any]:
        """Record one live observation trial for a hypothesis and recompute its evidence tier."""
        if provenance not in VALID_RESEARCH_EVIDENCE_PROVENANCES:
            raise ValueError(
                f"Forbidden observation provenance {provenance!r}; simulated/synthetic data cannot verify hypotheses."
            )
        if verdict not in ("support", "contradict", "inconclusive"):
            raise ValueError(f"Invalid hypothesis trial verdict: {verdict!r}")
        hyp = self.brain.db.get_research_hypothesis(hypothesis_id)
        if not hyp:
            raise KeyError(f"Unknown hypothesis_id: {hypothesis_id}")
        # Do not count empty replies as confirming/contradicting live proof
        eff_verdict = verdict if raw_lines else "inconclusive"
        sup = int(hyp.get("supporting_count") or 0) + (1 if eff_verdict == "support" else 0)
        con = int(hyp.get("contradicting_count") or 0) + (1 if eff_verdict == "contradict" else 0)
        inc = int(hyp.get("inconclusive_count") or 0) + (1 if eff_verdict == "inconclusive" else 0)
        min_req = max(2, int(hyp.get("min_confirmations") or self.default_min_confirmations))
        tier, status, conf = classify_evidence_tier(sup, con, inc, min_confirmations=min_req)

        obs_list = list(hyp.get("observations") or [])
        obs_list.append(
            {
                "trial": len(obs_list) + 1,
                "char_key": self.char_key,
                "verdict": eff_verdict,
                "observed_value": str(observed_value),
                "provenance": provenance if raw_lines else "unverified",
                "raw_excerpt": "\n".join(strip_ansi(l) for l in raw_lines[:8]),
                "notes": str(notes),
                "recorded_at": datetime.now(timezone.utc).isoformat(),
            }
        )
        contradiction_id = hyp.get("contradiction_id")
        if tier == "contradicted" and contradiction_id is None:
            contradiction_id = self.brain.db.record_knowledge_contradiction(
                hyp["entity_type"],
                hyp["entity_name"],
                hyp["field_name"],
                claim_a_value=str(hyp.get("expected_value") or hyp.get("documented_value") or "prior_expectation"),
                claim_a_provenance="documented" if hyp.get("documented_value") else "live_observation",
                claim_a_source=str(hyp.get("documented_source") or f"hypothesis:{hypothesis_id}"),
                claim_a_confidence=0.6,
                claim_b_value=str(observed_value),
                claim_b_provenance="live_observation",
                claim_b_source=f"char:{self.char_key}:hypothesis:{hypothesis_id}",
                claim_b_confidence=conf,
                status="open",
                resolution_note="Conflicting live observations collected; awaiting additional controlled trials.",
            )
        res_note = hyp.get("resolution_note") or ""
        unc_note = hyp.get("uncertainty_notes") or ""
        if tier == "verified_mechanic":
            res_note = f"Verified across {sup} consistent live observations with 0 contradictions."
            unc_note = ""
            if hasattr(self.brain, "world_intel"):
                self.brain.world_intel.record_fact(
                    hyp["entity_type"],
                    hyp["entity_name"],
                    hyp["field_name"],
                    str(observed_value or hyp.get("expected_value")),
                    source=f"hypothesis:{hypothesis_id}",
                    provenance="verified_mechanic",
                    confidence=conf,
                )
        elif tier == "single_observation":
            unc_note = f"Only 1 live observation recorded ({sup}/{min_req}); not yet promoted to verified_mechanic."
        elif tier == "repeated_observation":
            unc_note = f"{sup}/{min_req} confirming live observations recorded; awaiting final confirmation."
        elif tier == "contradicted":
            unc_note = f"Mixed evidence (support={sup}, contradict={con}); manual/additional controlled trials required."

        return self.brain.db.upsert_research_hypothesis(
            hypothesis_id,
            char_key=hyp.get("char_key") or self.char_key,
            entity_type=hyp["entity_type"],
            entity_name=hyp["entity_name"],
            field_name=hyp["field_name"],
            statement=hyp["statement"],
            expected_value=hyp.get("expected_value") or "",
            documented_value=hyp.get("documented_value") or "",
            documented_source=hyp.get("documented_source") or "",
            test_commands=hyp.get("test_commands") or [],
            evidence_tier=tier,
            supporting_count=sup,
            contradicting_count=con,
            inconclusive_count=inc,
            min_confirmations=min_req,
            confidence=conf,
            observations=obs_list,
            contradiction_id=contradiction_id,
            uncertainty_notes=unc_note,
            resolution_note=res_note,
            status=status,
        )

    def compare_against_help_and_log(
        self,
        entity_type: str,
        entity_name: str,
        field_name: str,
        observed_value: Any,
        *,
        raw_lines: list[str],
        test_commands: Optional[list[str]] = None,
    ) -> Optional[dict[str, Any]]:
        """Compare a live observed value with documented WorldIntelligence facts; open contradiction + hypothesis if divergent."""
        if not hasattr(self.brain, "world_intel") or not raw_lines:
            return None
        eff = self.brain.world_intel.get_effective_fact(entity_type, entity_name, field_name)
        doc_val = None
        doc_src = "help"
        if isinstance(eff, dict):
            eff_prov = eff.get("effective_provenance") or eff.get("provenance")
            eff_val = eff.get("effective_value") if "effective_value" in eff else eff.get("value")
            for cand in (eff.get("candidates") or eff.get("claims") or []):
                if cand.get("provenance") in ("documented", "help", "cartobot") and cand.get("value") is not None:
                    doc_val = cand.get("value")
                    doc_src = str(cand.get("source_topic") or cand.get("source") or cand.get("provenance") or "help")
                    break
            if doc_val is None and eff_prov in ("documented", "help", "cartobot") and eff_val is not None:
                doc_val = eff_val
                doc_src = str(eff.get("source_topic") or eff.get("source") or eff_prov)
        if doc_val is None:
            return None
        mismatch = detect_help_contradiction(
            entity_type, entity_name, field_name, doc_val, observed_value, documented_source=doc_src
        )
        if not mismatch:
            return None
        cid = self.brain.db.record_knowledge_contradiction(
            entity_type,
            entity_name,
            field_name,
            claim_a_value=mismatch["documented_value"],
            claim_a_provenance="documented",
            claim_a_source=doc_src,
            claim_a_confidence=0.70,
            claim_b_value=mismatch["observed_value"],
            claim_b_provenance="live_observation",
            claim_b_source=f"char:{self.char_key}",
            claim_b_confidence=0.55,
            status="open",
            resolution_note=mismatch["statement"],
        )
        hyp = self.register_hypothesis(
            entity_type=entity_type,
            entity_name=entity_name,
            field_name=field_name,
            statement=mismatch["statement"],
            expected_value=mismatch["observed_value"],
            documented_value=mismatch["documented_value"],
            documented_source=doc_src,
            test_commands=test_commands or [],
            contradiction_id=cid,
            uncertainty_notes="Live observation contradicted documentation; requires repeated trials.",
        )
        updated = self.record_hypothesis_observation(
            hyp["hypothesis_id"],
            verdict="support",
            observed_value=mismatch["observed_value"],
            raw_lines=raw_lines,
            notes="Initial live observation diverging from help documentation.",
        )
        return {"contradiction_id": cid, "mismatch": mismatch, "hypothesis": updated}

    async def test_ability(
        self,
        ability_name: str,
        *,
        command: Optional[str] = None,
        category: str = "skill",
    ) -> dict[str, Any]:
        """Run a controlled live experiment testing a class ability, spell, or travel command."""
        self._assert_active_phase1()
        ab = ability_name.strip().lower()
        cmd = (command or ab).strip()
        before = self.brain.db.get_character_state()
        exp = await self.session.run_experiment(
            title=f"Live {category} trial: {ab}",
            hypothesis=f"Measure live cost, outcome, and restrictions of '{cmd}' for {self.char_name}.",
            commands=[cmd],
            protocol={
                "transport": "dev_telnet_research",
                "command_gate": True,
                "char_key": self.char_key,
                "category": category,
            },
            variables={
                "level": before.get("level"),
                "room_vnum": before.get("room_vnum"),
                "resource_before": before.get("resource_cur"),
                "mv_before": before.get("mv_cur"),
            },
            provenance="live_observation",
            respect_cooldown=False,
        )
        after = self.brain.db.get_character_state()
        obs_list = exp.get("raw_observations") or []
        raw_lines = list(obs_list[0].get("raw_lines") or []) if obs_list else []
        plain_lines = list(obs_list[0].get("plain_lines") or []) if obs_list else []
        sig = extract_room_and_event_signals(plain_lines)
        res_cost = (
            max(0, int(before["resource_cur"]) - int(after["resource_cur"]))
            if (before.get("resource_cur") is not None and after.get("resource_cur") is not None)
            else None
        )
        mv_cost = (
            max(0, int(before["mv_cur"]) - int(after["mv_cur"]))
            if (before.get("mv_cur") is not None and after.get("mv_cur") is not None)
            else None
        )
        moved = (before.get("room_vnum") != after.get("room_vnum")) or (before.get("room_key") != after.get("room_key"))
        if raw_lines:
            self.brain.db.record_raw_research_observation(
                self.char_name,
                session_id=self.session.session_id,
                category="ability_test",
                command=cmd,
                raw_ansi="\n".join(raw_lines),
                plain_text="\n".join(plain_lines),
                room_key=str(after.get("room_key") or ""),
                room_vnum=after.get("room_vnum"),
                area_name=str(after.get("room_area") or ""),
                parsed_summary={"resource_cost": res_cost, "mv_cost": mv_cost, "moved": moved, "failures": sig.get("failures", [])},
                used_for_decision=True,
                provenance="live_observation",
            )
            if moved and after.get("room_area"):
                self.brain.db.upsert_world_relationship(
                    "travel_method", cmd, "travels_to", "area", str(after.get("room_area")),
                    conditions={"from_room": before.get("room_vnum"), "to_room": after.get("room_vnum"), "mv_cost": mv_cost, "resource_cost": res_cost},
                    source_topic=f"char:{self.char_key}",
                    provenance="live_observation",
                    confidence=0.80,
                )
        contradiction = None
        if res_cost is not None and res_cost > 0:
            contradiction = self.compare_against_help_and_log(
                category, ab, "resource_cost", str(res_cost),
                raw_lines=raw_lines, test_commands=[cmd],
            )
            if contradiction is None:
                hyp = self.register_hypothesis(
                    entity_type=category,
                    entity_name=ab,
                    field_name="resource_cost",
                    statement=f"Ability '{ab}' consumes {res_cost} {before.get('resource_type') or 'mana'} per use.",
                    expected_value=str(res_cost),
                    test_commands=[cmd],
                )
                self.record_hypothesis_observation(
                    hyp["hypothesis_id"],
                    verdict="support" if str(res_cost) == str(hyp.get("expected_value")) else "contradict",
                    observed_value=str(res_cost),
                    raw_lines=raw_lines,
                )
            if hasattr(self.brain, "world_intel"):
                try:
                    mhyp = self.brain.world_intel.create_undocumented_hypothesis(
                        entity_type=category,
                        entity_name=ab,
                        field_name="resource_cost",
                        statement=f"Ability '{ab}' consumes resource per live cast.",
                        prediction=f"'{cmd}' drains resource consistently across clean trials.",
                        treatment_commands=[cmd],
                        control_commands=["score"],
                        char_key=self.char_key,
                        expected_observation=str(res_cost),
                        min_clean_trials=3,
                        min_control_trials=0,
                    )
                    self.brain.world_intel.record_controlled_trial(
                        mhyp["hypothesis_id"],
                        char_key=self.char_key,
                        trial_arm="treatment",
                        command=cmd,
                        pre_state=before,
                        raw_response="\n".join(raw_lines),
                        plain_response="\n".join(plain_lines),
                        post_state=after,
                        observed_metric=float(res_cost),
                        observed_label=f"cost={res_cost}",
                        context_key=f"{before.get('class_name') or 'unknown'}:lvl{before.get('level') or 1}",
                        provenance="live_observation",
                    )
                except Exception:
                    pass
        exp_outcomes = list(exp.get("outcomes") or [])
        failures = list(sig.get("failures") or [])
        for eo in exp_outcomes:
            if str(eo.get("outcome") or "").lower() != "ok":
                reason = str(eo.get("failure_reason") or eo.get("error") or eo.get("outcome") or "failed")
                if reason not in failures:
                    failures.append(reason)
        self._tested_abilities.add(ab)
        return {
            "ability": ab,
            "command": cmd,
            "experiment": exp,
            "resource_cost": res_cost,
            "mv_cost": mv_cost,
            "moved": moved,
            "failures": failures,
            "contradiction": contradiction,
            "raw_lines": raw_lines,
            "plain_lines": plain_lines,
        }

    async def run_controlled_hypothesis_experiment(
        self,
        hypothesis_id_or_claim: str | dict[str, Any],
        *,
        treatment_commands: Optional[list[str]] = None,
        control_commands: Optional[list[str]] = None,
        max_trials: int = 3,
        include_control_arm: bool = True,
        metric_extractor: Optional[Callable[[dict[str, Any], dict[str, Any], list[str]], Optional[float]]] = None,
        context_key: str = "",
    ) -> dict[str, Any]:
        """Execute a controlled, repeatable experiment via CommandGate and evaluate statistics."""
        self._assert_active_phase1()
        wi = self.brain.world_intel
        if isinstance(hypothesis_id_or_claim, dict) and "claim_id" in hypothesis_id_or_claim:
            hyp = wi.create_hypothesis_from_claim(
                hypothesis_id_or_claim,
                test_commands=treatment_commands,
                control_commands=control_commands,
            )
            hid = hyp["hypothesis_id"]
        elif str(hypothesis_id_or_claim).startswith("clm_"):
            hyp = wi.create_hypothesis_from_claim(
                str(hypothesis_id_or_claim),
                test_commands=treatment_commands,
                control_commands=control_commands,
            )
            hid = hyp["hypothesis_id"]
        else:
            hid = str(hypothesis_id_or_claim)
            hyp = self.brain.db.get_mechanic_hypothesis(hid)
            if hyp is None:
                raise KeyError(f"Unknown hypothesis: {hid}")

        prot = self.brain.db.get_experiment_protocol("prot_" + hid) or {}
        treat_cmds = list(treatment_commands or prot.get("treatment_commands") or [])
        ctrl_cmds = list(control_commands or prot.get("control_commands") or ([] if not include_control_arm else ["look"]))
        safety = dict(hyp.get("safety_requirements") or prot.get("safety_bounds") or {})
        min_hp_pct = float(safety.get("min_hp_pct") or 0.5)

        def _default_metric(pre: dict[str, Any], post: dict[str, Any], plines: list[str]) -> Optional[float]:
            if "cost" in str(hyp.get("field_name") or "").lower():
                if pre.get("resource_cur") is not None and post.get("resource_cur") is not None:
                    return float(max(0, int(pre["resource_cur"]) - int(post["resource_cur"])))
            sig = extract_room_and_event_signals(plines)
            if sig.get("failures"):
                return 0.0
            return 1.0 if plines else None

        extractor = metric_extractor or _default_metric
        trials_recorded: list[dict[str, Any]] = []
        arms: list[tuple[str, str]] = []
        if include_control_arm and ctrl_cmds:
            for i in range(max(1, min(2, int(max_trials)))):
                arms.append(("control", ctrl_cmds[i % len(ctrl_cmds)]))
        if treat_cmds:
            for i in range(max(1, int(max_trials))):
                arms.append(("treatment", treat_cmds[i % len(treat_cmds)]))

        aborted_reason = None
        for arm, cmd in arms:
            if self.brain.kill_switch_active or not self.session.is_authenticated:
                aborted_reason = "botstop_or_disconnected"
                break
            pre = self.brain.db.get_character_state()
            hp_c, hp_m = pre.get("hp_cur"), pre.get("hp_max")
            if hp_c is not None and hp_m and hp_m > 0 and (float(hp_c) / float(hp_m)) < min_hp_pct:
                aborted_reason = "safety_hp_threshold"
                break
            t0_u = float(self.brain._wall_clock()) if hasattr(self.brain, "_wall_clock") and self.brain._wall_clock else float(time.time())
            try:
                res = await self._send_and_archive(cmd, category="hypothesis", respect_cooldown=False)
            except FailedActionError as exc:
                aborted_reason = f"command_gate_blocked:{exc}"
                break
            t1_u = float(self.brain._wall_clock()) if hasattr(self.brain, "_wall_clock") and self.brain._wall_clock else float(time.time())
            post = self.brain.db.get_character_state()
            raw_l = list(res.get("raw_lines") or [])
            plain_l = list(res.get("plain_lines") or [])
            metric = extractor(pre, post, plain_l)
            ck = context_key or f"{post.get('class_name') or pre.get('class_name') or 'unknown'}:lvl{post.get('level') or pre.get('level') or 1}"
            rec = wi.record_controlled_trial(
                hid,
                char_key=self.char_key,
                trial_arm=arm,
                command=cmd,
                pre_state=pre,
                raw_response="\n".join(raw_l),
                plain_response="\n".join(plain_l),
                post_state=post,
                observed_metric=metric,
                observed_label=f"{arm}:{metric}",
                started_utc=t0_u,
                completed_utc=t1_u,
                context_key=ck,
                provenance="live_observation",
                auto_evaluate=False,
            )
            trials_recorded.append(rec["trial"])

        eval_res = wi.evaluate_hypothesis_trials(hid)
        return {
            "hypothesis_id": hid,
            "trials_recorded": len(trials_recorded),
            "aborted_reason": aborted_reason,
            **eval_res,
        }

    def _sync_room_from_lines(
        self,
        plain_lines: list[str],
        *,
        raw_lines: Optional[list[str]] = None,
        fallback_area: Optional[str] = None,
    ) -> dict[str, Any]:
        """Parse a room/look block and persist room title, area, synthetic/real vnum, exits, mobs, and items."""
        st = self.brain.db.get_character_state()
        area_hint = str(fallback_area or st.get("room_area") or self._where_area_hint or "Unknown Area").strip() or "Unknown Area"
        if area_hint == "Unknown Area" and self._where_area_hint:
            area_hint = self._where_area_hint
        parsed = parse_look_block(plain_lines, fallback_area=area_hint)
        area = str(parsed.area_hint or area_hint or "Unknown Area").strip() or "Unknown Area"
        title = str(parsed.title or "").strip()
        if not title or title == "Unknown Room":
            return {
                "synced": False,
                "room_key": st.get("room_key"),
                "room_vnum": st.get("room_vnum"),
                "title": st.get("room_title"),
                "area": area,
            }

        has_real_vnum = bool(st.get("prompt_has_vnum")) and st.get("room_vnum") is not None
        if has_real_vnum:
            eff_vnum = int(st["room_vnum"])
            is_synthetic = False
        else:
            existing_syn = self.brain.db.conn.execute(
                """
                SELECT area, vnum FROM rooms
                WHERE is_synthetic_vnum = 1 AND title = ? AND COALESCE(exits_raw, '') = ?
                LIMIT 1
                """,
                (title, parsed.exits_raw or ""),
            ).fetchone()
            if existing_syn and (area == "Unknown Area" or existing_syn["area"] == area):
                area = str(existing_syn["area"] or area)
                eff_vnum = int(existing_syn["vnum"])
            else:
                eff_vnum = synthetic_room_vnum(area, title, parsed.exits_raw)
            is_synthetic = True

        room_key = self.brain.db.upsert_room(
            vnum=eff_vnum,
            title=title,
            area=area,
            description=parsed.description,
            exits_raw=parsed.exits_raw,
            sector=parsed.sector,
            items_seen=parsed.items_seen or None,
            mobs_seen=parsed.mobs_seen or None,
            raw_ansi_look="\n".join(raw_lines or plain_lines) or None,
            visited=True,
            is_synthetic_vnum=is_synthetic,
            replace_mobs_seen=True,
        )
        for ex in parsed.exits:
            self.brain.db.upsert_room_exit(
                from_room_key=room_key,
                direction=ex.direction,
                door_name=ex.door_name,
                is_closed=ex.is_closed,
                is_locked=ex.is_locked,
            )
        self.brain.db.update_character_vitals(
            room_vnum=eff_vnum,
            room_title=title,
            room_area=area,
            room_key=room_key,
        )
        if hasattr(self.brain, "mapper") and self.brain.mapper is not None:
            self.brain.mapper.current_room_key = room_key
        return {
            "synced": True,
            "room_key": room_key,
            "room_vnum": eff_vnum,
            "title": title,
            "area": area,
            "exits": [ex.direction for ex in parsed.exits],
            "parsed": parsed,
        }

    async def _handle_hilorex_if_pending(self, plain_lines: Optional[list[str]] = None) -> bool:
        """Await background login worker if active and answer Hilorex 'say no' if pending."""
        login_task = getattr(self.brain, "_login_worker_task", None)
        if login_task is not None and not login_task.done():
            try:
                await login_task
            except Exception:
                pass
        lines = [strip_ansi(str(l)).strip() for l in (plain_lines or []) if strip_ansi(str(l)).strip()]
        hilorex_seen_here = any(HILOREX_NEW_CHAR_RE.search(l) for l in lines)
        if hilorex_seen_here:
            self.brain.login.hilorex_prompt_seen = True
            self.brain.db.set_kv("hilorex_new_char_prompt_seen", True)
        if self.brain.login.hilorex_prompt_seen and not self.brain.login.hilorex_answered:
            await self.brain.login.answer_hilorex_say_no(prompt_lines=lines)
            return True
        return False

    # ── Execution cycle & adaptive strategy update ────────────────────────────

    def _update_strategy_outcome(
        self,
        *,
        level_band: str,
        class_race_key: str,
        strategy_key: str,
        objective_kind: str,
        outcome: str,
        xp_delta: int,
        duration_sec: float,
        died: bool,
        lesson: str,
    ) -> dict[str, Any]:
        rows = self.brain.db.list_research_strategy_stats(
            char_key=self.char_key,
            class_race_key=class_race_key,
            level_band=level_band,
            limit=200,
        )
        prev = next((r for r in rows if r["strategy_key"] == strategy_key), None)
        attempts = int((prev or {}).get("attempts") or 0) + 1
        successes = int((prev or {}).get("successes") or 0) + (1 if outcome in ("succeeded", "partial") else 0)
        failures = int((prev or {}).get("failures") or 0) + (1 if outcome in ("failed", "blocked") else 0)
        deaths = int((prev or {}).get("deaths") or 0) + (1 if died else 0)
        total_xp = int((prev or {}).get("total_xp_gained") or 0) + max(0, int(xp_delta))
        total_dur = float((prev or {}).get("total_duration_sec") or 0.0) + max(0.05, float(duration_sec))
        avg_xpm = round((total_xp / total_dur) * 60.0, 2)
        sr = round(successes / float(attempts), 4)
        adaptive = compute_adaptive_strategy_score(attempts, successes, failures, deaths, avg_xpm)
        cooldown_iso: Optional[str] = None
        if died:
            cooldown_iso = (datetime.now(timezone.utc) + timedelta(minutes=15)).isoformat()
        elif outcome in ("failed", "blocked") and failures >= 2:
            cooldown_iso = (datetime.now(timezone.utc) + timedelta(minutes=3 * min(5, failures))).isoformat()
        return self.brain.db.upsert_research_strategy_stat(
            self.char_name,
            class_race_key=class_race_key,
            level_band=level_band,
            strategy_key=strategy_key,
            objective_kind=objective_kind,
            attempts=attempts,
            successes=successes,
            failures=failures,
            deaths=deaths,
            total_xp_gained=total_xp,
            total_duration_sec=total_dur,
            avg_xp_per_min=avg_xpm,
            success_rate=sr,
            adaptive_score=adaptive,
            last_outcome=outcome,
            last_lesson=lesson,
            cooldown_until_iso=cooldown_iso,
        )

    async def _maybe_verify_bot_prompts(self) -> bool:
        """Verify and enable [BOT|...] prompts once per room when outside starter tutorial rooms."""
        if not hasattr(self.brain, "prompt_manager") or not self.session.is_authenticated:
            return False
        st = self.brain.db.get_character_state()
        if bool(st.get("in_combat")):
            return False
        cur_title_low = str(st.get("room_title") or "").strip().lower()
        cur_rk_str = str(st.get("room_key") or cur_title_low)
        orig_p = str(self.brain.db.get_kv("prompt_original") or "").strip()
        if (
            (int(st.get("prompt_verified") or 0) == 0 or "type help start" in orig_p.lower())
            and cur_title_low
            and cur_title_low not in ("an unsettling journey", "hilorex's library")
            and self._prompt_retry_room != cur_rk_str
        ):
            self._prompt_retry_attempted = True
            self._prompt_retry_room = cur_rk_str
            try:
                if "type help start" in orig_p.lower():
                    self.brain.db.set_kv("prompt_original", None)
                    self.brain.db.update_character_vitals(prompt_verified=0)
                return bool(await self.brain.prompt_manager.verify_and_enable_bot_prompts())
            except Exception:
                return False
        return False

    async def execute_cycle(
        self, *, objective: Optional[ProgressionObjective] = None
    ) -> dict[str, Any]:
        """Execute one full assess -> select -> act (via CommandGate) -> measure -> persist cycle."""
        self._assert_active_phase1()
        if not self._initialized:
            await self.initialize_character()
        await self._maybe_verify_bot_prompts()

        t0 = time.monotonic()
        before_prof = self.brain.db.get_research_character(self.char_key) or {}
        before_st = self.brain.db.get_character_state()
        assessment = self.assess_character()
        obj = objective or self.select_next_objective(assessment)
        cycle_num = int(before_prof.get("cycles_completed") or 0) + 1
        self._sync_character_profile(current_objective=f"{obj.kind}:{obj.target}", status="active")

        commands_used: list[str] = []
        raw_collected: list[str] = []
        plain_collected: list[str] = []
        outcome = "no_change"
        lesson = ""
        score_ov: dict[str, Any] = {}
        eq_update: Optional[list[Any]] = None
        inv_update: Optional[list[Any]] = None
        skills_update: Optional[dict[str, int]] = None
        xp_msg_gain = 0
        kills = 0
        died = False
        quests_done = 0

        def _collect(res: dict[str, Any], cmd_label: str) -> dict[str, Any]:
            nonlocal xp_msg_gain, kills, died, quests_done
            commands_used.append(cmd_label)
            rl = list(res.get("raw_lines") or [])
            pl = list(res.get("plain_lines") or [])
            raw_collected.extend(rl)
            plain_collected.extend(pl)
            sig = res.get("signals") or extract_room_and_event_signals(pl)
            xp_msg_gain += int(sig.get("xp_gained") or 0)
            kills += int(sig.get("kills") or 0)
            died = died or bool(sig.get("died"))
            if sig.get("quest_completed"):
                quests_done += 1
            if sig.get("new_level_hint"):
                score_ov["level"] = max(int(score_ov.get("level") or 0), int(sig["new_level_hint"]))
            elif sig.get("leveled_up"):
                score_ov["level"] = max(int(score_ov.get("level") or 0), int(assessment["level"]) + 1)
            return sig

        try:
            with self.brain.live_intel.enter_objective(
                objective=f"research:{obj.kind}",
                task_type=obj.kind,
                reason=obj.rationale,
                target=obj.target,
                module="dod_bot_pkg.research_progression",
                method="execute_cycle",
            ):
                if obj.kind == "survival_recover":
                    if hasattr(self.brain, "combat") and getattr(self.brain.combat, "hunger_pending", False):
                        try:
                            await self.brain.survival.satisfy_hunger()
                            self.brain.combat.hunger_pending = False
                        except Exception:
                            pass
                    if hasattr(self.brain, "combat") and getattr(self.brain.combat, "thirst_pending", False):
                        try:
                            await self.brain.survival.satisfy_thirst()
                            self.brain.combat.thirst_pending = False
                        except Exception:
                            pass
                    r_rest = await self.brain.survival.rest_for_next_fight(mapper=getattr(self.brain, "mapper", None))
                    commands_used.extend(list(r_rest.get("commands") or []))
                    if r_rest.get("rested") or r_rest.get("ooc_healed"):
                        outcome = "succeeded"
                        lesson = f"Survival recovery ({r_rest.get('reason')}; hp={self.brain.db.get_character_state().get('hp_cur')})."
                    elif r_rest.get("reason") == "ready_for_next_fight":
                        outcome = "partial"
                        lesson = "Vitals already met rest threshold."
                    else:
                        r = await self._send_and_archive("rest", category="exploration", cooldown_key=f"dev_rest:{self.char_key}", respect_cooldown=False)
                        _collect(r, "rest")
                        r2 = await self._send_and_archive("stand", category="exploration", cooldown_key=f"dev_stand:{self.char_key}", respect_cooldown=False)
                        _collect(r2, "stand")
                        outcome = "succeeded" if raw_collected else "no_change"
                        lesson = f"Fallback rest/stand cycle ({r_rest.get('reason')})."

                elif obj.kind == "bootstrap":
                    await self._handle_hilorex_if_pending()
                    b_res = await self.brain.bootstrap.run_next_step()
                    b_status = str(b_res.get("status") or "").lower()
                    if b_status == "done" or b_res.get("completed") or b_res.get("ok"):
                        outcome = "succeeded"
                    elif b_status == "failed":
                        outcome = "failed"
                    else:
                        outcome = "partial"
                    commands_used.append(f"bootstrap:{obj.target}")
                    lesson = f"Bootstrap step '{obj.target}': {b_status or outcome} ({b_res.get('reason') or b_res.get('summary') or ''})."
                    try:
                        r_bl = await self._send_and_archive("look", category="exploration", respect_cooldown=False)
                        bl_plain = list(r_bl.get("plain_lines") or [])
                        self._last_room_signals = dict(_collect(r_bl, "look"))
                        self._sync_room_from_lines(bl_plain, raw_lines=list(r_bl.get("raw_lines") or []))
                    except Exception:
                        pass
                    if obj.target in ("starter_chest", "starter_smithy") and outcome in ("succeeded", "partial"):
                        try:
                            r_eq = await self._send_and_archive("equipment", category="equipment", respect_cooldown=False)
                            _collect(r_eq, "equipment")
                            eq_update = _parse_equipment_fallback(r_eq.get("plain_lines") or [])
                            if hasattr(self.brain.equipment, "parse_equipment_output") and r_eq.get("plain_lines"):
                                self.brain.equipment.parse_equipment_output(r_eq.get("plain_lines") or [])
                            r_inv = await self._send_and_archive("inventory", category="equipment", respect_cooldown=False)
                            _collect(r_inv, "inventory")
                            inv_update = _parse_inventory_fallback(r_inv.get("plain_lines") or [])
                            if hasattr(self.brain.equipment, "parse_inventory_output") and r_inv.get("plain_lines"):
                                self.brain.equipment.parse_inventory_output(r_inv.get("plain_lines") or [])
                        except Exception:
                            pass

                elif obj.kind == "hlist_crawl":
                    rep = await self.session.run_hlist_crawl(max_fetches=self.hlist_batch_size)
                    if hasattr(self.brain, "world_intel"):
                        self.brain.world_intel.index_all_help_topics(incremental=True)
                    commands_used.append("hlist_crawl")
                    outcome = "succeeded" if int(rep.get("acquired_count") or 0) > 0 else "no_change"

                elif obj.kind == "equipment_upgrade":
                    if obj.metadata.get("restock") and hasattr(self.brain, "supplies"):
                        rs_res = await self.brain.supplies.restock_supplies(mapper=getattr(self.brain, "mapper", None))
                        commands_used.append("supplies:restock")
                        outcome = "succeeded" if rs_res.get("restocked") else "no_change"
                        lesson = f"Supply restock: {rs_res.get('reason') or rs_res.get('purchased', [])}."
                    else:
                        item_meta = obj.metadata.get("item") or {}
                        reach_u = item_meta.get("reachable_upgrade")
                        equipped_any = False
                        failed_msg = ""
                        if reach_u and reach_u.get("source") == "shop" and reach_u.get("room_key") and hasattr(self.brain, "mapper"):
                            moved = await self.brain.mapper.travel_to_destination(
                                goal_room_key=str(reach_u["room_key"]),
                                ladder=getattr(self.brain, "ladder", None),
                                world_intel=getattr(self.brain, "world_intel", None),
                            )
                            if moved.get("arrived"):
                                kw_buy = self.brain.equipment.derive_item_keyword(str(reach_u["item_name"]))
                                r_buy = await self._send_and_archive(f"buy {kw_buy}", category="equipment", respect_cooldown=False)
                                _collect(r_buy, f"buy {kw_buy}")
                        if hasattr(self.brain, "equipment") and hasattr(self.brain.equipment, "apply_best_known_loadout"):
                            try:
                                lo_res = await self.brain.equipment.apply_best_known_loadout()
                                commands_used.append("equipment:apply_best_known_loadout")
                                if lo_res.get("equipped"):
                                    equipped_any = True
                            except Exception:
                                pass
                        kw = str(item_meta.get("keyword") or obj.target)
                        if not equipped_any and kw and kw != "restock_supplies":
                            r = await self._send_and_archive(f"wear {kw}", category="equipment", respect_cooldown=False)
                            sig = _collect(r, f"wear {kw}")
                            if sig.get("failures"):
                                failed_msg = sig["failures"][0][:80]
                            else:
                                equipped_any = True
                        r_eq = await self._send_and_archive("equipment", category="equipment", respect_cooldown=False)
                        _collect(r_eq, "equipment")
                        eq_update = _parse_equipment_fallback(r_eq.get("plain_lines") or [])
                        if hasattr(self.brain.equipment, "parse_equipment_output") and r_eq.get("plain_lines"):
                            self.brain.equipment.parse_equipment_output(r_eq.get("plain_lines") or [])
                        r_inv = await self._send_and_archive("inventory", category="equipment", respect_cooldown=False)
                        _collect(r_inv, "inventory")
                        inv_update = _parse_inventory_fallback(r_inv.get("plain_lines") or [])
                        if hasattr(self.brain.equipment, "parse_inventory_output") and r_inv.get("plain_lines"):
                            self.brain.equipment.parse_inventory_output(r_inv.get("plain_lines") or [])
                        if equipped_any:
                            outcome = "succeeded"
                            lesson = f"Equipped upgrade '{kw}' and refreshed loadout."
                        else:
                            outcome = "failed"
                            lesson = f"Cannot equip '{kw}': {failed_msg or 'no_upgrade_equipped'}"

                elif obj.kind == "train_practice":
                    trains = int(obj.metadata.get("trains") or assessment.get("train_points") or 0)
                    pracs = int(obj.metadata.get("practices") or assessment.get("practice_points") or 0)
                    mapper_obj = getattr(self.brain, "mapper", None)
                    trained_skills: list[Any] = []
                    trained_stats: list[Any] = []
                    reason_tr = ""
                    if pracs > 0 and hasattr(self.brain, "skills") and hasattr(self.brain.skills, "train_unlocked_skills"):
                        tr_res = await self.brain.skills.train_unlocked_skills(mapper=mapper_obj)
                        commands_used.append("skills:train_unlocked_skills")
                        trained_skills = list(tr_res.get("trained") or [])
                        trained_stats = list(tr_res.get("stats_trained") or [])
                        reason_tr = str(tr_res.get("reason") or "")
                    elif trains > 0 and hasattr(self.brain, "skills") and hasattr(self.brain.skills, "train_stats_at_trainer"):
                        st_res = await self.brain.skills.train_stats_at_trainer(mapper=mapper_obj)
                        commands_used.append("skills:train_stats_at_trainer")
                        trained_stats = list(st_res.get("trained") or [])
                        reason_tr = str(st_res.get("reason") or "")

                    # Refresh live practice & score snapshots so DB/profile reflect spent points
                    r_pl = await self._send_and_archive("practice", category="training", respect_cooldown=False)
                    _collect(r_pl, "practice")
                    pl_lines = r_pl.get("plain_lines") or []
                    if hasattr(self.brain.skills, "parse_practice_output") and pl_lines:
                        try:
                            self.brain.skills.parse_practice_output(
                                pl_lines,
                                class_name=assessment.get("class_name"),
                                char_name=self.char_name,
                                authoritative=True,
                            )
                        except Exception:
                            pass
                    fb_sk, fb_types, pr_left = _parse_practice_with_sections(pl_lines)
                    self._practice_skill_types.update(fb_types)
                    skills_update = fb_sk or None
                    if pr_left is not None:
                        score_ov["practice_points"] = pr_left
                    if trained_stats:
                        score_ov["train_points"] = max(0, trains - len(trained_stats))
                    if trained_skills or trained_stats:
                        outcome = "succeeded"
                    elif reason_tr in ("trainer_not_found", "travel_failed", "trainer_absent_in_room"):
                        outcome = "failed"
                    else:
                        outcome = "partial"
                    lesson = (
                        f"Trainer cycle ({reason_tr or 'ok'}): trained_skills={len(trained_skills)}, "
                        f"trained_stats={len(trained_stats)}."
                    )

                elif obj.kind == "quest":
                    q_meta = obj.metadata.get("quest") or {}
                    local_qg_here = "quest_giver" in (self._last_room_signals.get("roles") or [])
                    if (
                        (q_meta.get("source") == "live_room" or obj.target == "local_quest_giver")
                        and not assessment.get("active_quests")
                    ):
                        r_q = await self._send_and_archive("quest request", category="quest", respect_cooldown=False)
                        sig_q = _collect(r_q, "quest request")
                        r_ql = await self._send_and_archive("quests", category="quest", respect_cooldown=False)
                        _collect(r_ql, "quests")
                        if hasattr(self.brain.quests, "parse_quests_output") and r_ql.get("plain_lines"):
                            self.brain.quests.parse_quests_output(r_ql.get("plain_lines") or [])
                        outcome = "failed" if sig_q.get("failures") else "succeeded"
                        lesson = f"Requested quest from local quest giver ({outcome})."
                    elif hasattr(self.brain, "quests") and hasattr(self.brain.quests, "run_quest_step"):
                        q_res = await self.brain.quests.run_quest_step(
                            target_quest=str(q_meta.get("name") or "") or None,
                            mapper=getattr(self.brain, "mapper", None),
                            combat=getattr(self.brain, "combat", None),
                            skills=getattr(self.brain, "skills", None),
                            bosses=getattr(self.brain, "bosses", None),
                        )
                        commands_used.append(f"quests:run_quest_step:{q_res.get('quest') or obj.target}")
                        if q_res.get("executed") or q_res.get("completed"):
                            outcome = "succeeded"
                            lesson = f"Quest '{q_res.get('quest') or obj.target}': {q_res.get('reason') or q_res.get('step') or outcome}."
                        elif q_res.get("reason") in ("no_eligible_quest", "unknown_quest_type") and local_qg_here:
                            r_q = await self._send_and_archive("quest request", category="quest", respect_cooldown=False)
                            sig_q = _collect(r_q, "quest request")
                            r_ql = await self._send_and_archive("quests", category="quest", respect_cooldown=False)
                            _collect(r_ql, "quests")
                            if hasattr(self.brain.quests, "parse_quests_output") and r_ql.get("plain_lines"):
                                self.brain.quests.parse_quests_output(r_ql.get("plain_lines") or [])
                            outcome = "failed" if sig_q.get("failures") else "succeeded"
                            lesson = f"Requested quest from local quest giver ({outcome})."
                        elif q_res.get("reason") in ("no_eligible_quest", "unknown_quest_type"):
                            outcome = "no_change"
                            lesson = f"Quest '{q_res.get('quest') or obj.target}': {q_res.get('reason') or outcome}."
                        else:
                            outcome = "partial" if q_res.get("step") else "failed"
                            lesson = f"Quest '{q_res.get('quest') or obj.target}': {q_res.get('reason') or q_res.get('step') or outcome}."
                    else:
                        r_q2 = await self._send_and_archive("quest info", category="quest", respect_cooldown=False)
                        _collect(r_q2, "quest info")
                        outcome = "partial"

                elif obj.kind == "explore_map":
                    direction = obj.target.lower()
                    ladder_reloc = obj.metadata.get("ladder_relocate") or obj.metadata.get("recommended_area")
                    frontier_p = obj.metadata.get("frontier_path")
                    if ladder_reloc and hasattr(self.brain, "mapper"):
                        dest_area = str(
                            ladder_reloc.get("recommended_area")
                            or ladder_reloc.get("name")
                            or ladder_reloc.get("area_name")
                            or obj.area_name
                            or obj.target
                        ).strip()
                        tr_res = await self.brain.mapper.travel_to_destination(
                            destination_area=dest_area,
                            ladder=getattr(self.brain, "ladder", None),
                            world_intel=getattr(self.brain, "world_intel", None),
                        )
                        commands_used.append(f"travel:{dest_area}")
                        if tr_res.get("arrived"):
                            r_rl = await self._send_and_archive("look", category="exploration", respect_cooldown=False)
                            self._last_room_signals = dict(_collect(r_rl, "look"))
                            self._sync_room_from_lines(
                                list(r_rl.get("plain_lines") or []),
                                raw_lines=list(r_rl.get("raw_lines") or []),
                                fallback_area=dest_area,
                            )
                            outcome = "succeeded"
                            lesson = f"Relocated to '{dest_area}' via {tr_res.get('method')}."
                        else:
                            outcome = "failed"
                            lesson = f"Could not relocate to '{dest_area}': {tr_res.get('reason')}."
                    elif frontier_p and hasattr(self.brain, "mapper"):
                        moved_steps = 0
                        for d_step, exp_rk in list(frontier_p)[:12]:
                            if self.brain.kill_switch_active or not self.session.is_authenticated:
                                break
                            ok_f, new_rk = await self.brain.mapper.step_move(d_step, expected_to_key=exp_rk)
                            commands_used.append(d_step)
                            if not ok_f:
                                break
                            moved_steps += 1
                        r_rl = await self._send_and_archive("look", category="exploration", respect_cooldown=False)
                        self._last_room_signals = dict(_collect(r_rl, "look"))
                        self._sync_room_from_lines(
                            list(r_rl.get("plain_lines") or []),
                            raw_lines=list(r_rl.get("raw_lines") or []),
                        )
                        outcome = "succeeded" if moved_steps > 0 else "failed"
                        lesson = f"Frontier BFS stepped {moved_steps}/{len(frontier_p)} rooms toward unexplored exits."
                    elif direction in CARDINAL_DIRECTIONS:
                        from_rk = str(before_st.get("room_key") or (f"vnum:{before_st['room_vnum']}" if before_st.get("room_vnum") is not None else ""))
                        r_mv = await self._send_and_archive(direction, category="exploration", respect_cooldown=False)
                        sig_mv = _collect(r_mv, direction)
                        if sig_mv.get("failures"):
                            if from_rk and hasattr(self.brain.db, "record_exit_failure"):
                                self.brain.db.record_exit_failure(
                                    from_rk, direction, r_mv.get("plain_lines") or sig_mv["failures"]
                                )
                            outcome = "failed"
                            lesson = f"Exit '{direction}' blocked: {sig_mv['failures'][0][:80]}"
                        else:
                            plain_mv = list(r_mv.get("plain_lines") or [])
                            raw_mv = list(r_mv.get("raw_lines") or [])
                            self._last_room_signals = dict(sig_mv)
                            area_mv = str(before_st.get("room_area") or self._where_area_hint or "Unknown Area")
                            if before_st.get("room_vnum") is not None and (not from_rk or not self.brain.db.conn.execute("SELECT 1 FROM rooms WHERE room_key = ?", (from_rk,)).fetchone()):
                                from_rk = self.brain.db.upsert_room(
                                    int(before_st["room_vnum"]),
                                    str(before_st.get("room_title") or f"Room {before_st['room_vnum']}"),
                                    str(before_st.get("room_area") or area_mv),
                                    visited=True,
                                    is_synthetic_vnum=not bool(before_st.get("prompt_has_vnum")),
                                )
                            synced = self._sync_room_from_lines(
                                plain_mv,
                                raw_lines=raw_mv,
                                fallback_area=area_mv,
                            )
                            to_rk = str(synced.get("room_key") or "")
                            to_vnum = synced.get("room_vnum")
                            if from_rk and to_rk and from_rk != to_rk:
                                if self.brain.db.conn.execute("SELECT 1 FROM rooms WHERE room_key = ?", (from_rk,)).fetchone():
                                    self.brain.db.upsert_room_exit(
                                        from_rk,
                                        direction,
                                        to_room_key=to_rk,
                                        to_vnum=to_vnum,
                                        verified=True,
                                        clear_failure=True,
                                    )
                                self.brain.db.upsert_world_relationship(
                                    "room", from_rk, f"exit_{direction}", "room", to_rk,
                                    source_topic=f"char:{self.char_key}",
                                    provenance="live_observation",
                                    confidence=0.95,
                                )
                            if hasattr(self.brain, "mapper") and to_rk and synced.get("parsed"):
                                try:
                                    p_obj = synced["parsed"]
                                    self.brain.mapper.discover_room_mechanics(
                                        to_rk, p_obj.description, p_obj.items_seen, p_obj.mobs_seen, plain_mv, area=synced.get("area")
                                    )
                                except Exception:
                                    pass
                            answered_hilorex = await self._handle_hilorex_if_pending(plain_mv)
                            if answered_hilorex:
                                commands_used.append("say no")
                                r_after_h = await self._send_and_archive("look", category="exploration", respect_cooldown=False)
                                sig_ah = _collect(r_after_h, "look")
                                self._last_room_signals = dict(sig_ah)
                                self._sync_room_from_lines(
                                    list(r_after_h.get("plain_lines") or []),
                                    raw_lines=list(r_after_h.get("raw_lines") or []),
                                    fallback_area=area_mv,
                                )
                            await self._maybe_verify_bot_prompts()
                            outcome = "succeeded"
                            lesson = f"Mapped exit '{direction}' -> '{to_rk or 'observed'}' (roles={sig_mv.get('roles', [])})."
                    else:
                        r_lk = await self._send_and_archive("look", category="exploration", respect_cooldown=False)
                        lk_plain = list(r_lk.get("plain_lines") or [])
                        self._last_room_signals = dict(_collect(r_lk, "look"))
                        self._sync_room_from_lines(lk_plain, raw_lines=list(r_lk.get("raw_lines") or []))
                        await self._handle_hilorex_if_pending(lk_plain)
                        outcome = "partial" if raw_collected else "no_change"

                elif obj.kind == "ability_experiment":
                    ab = str(obj.metadata.get("ability") or obj.target)
                    ab_res = await self.test_ability(ab)
                    commands_used.append(ab_res["command"])
                    raw_collected.extend(ab_res.get("raw_lines") or [])
                    plain_collected.extend(ab_res.get("plain_lines") or [])
                    if ab_res.get("failures"):
                        outcome = "failed"
                    elif ab_res.get("raw_lines"):
                        outcome = "succeeded"
                    else:
                        outcome = "no_change"
                    lesson = f"Tested '{ab}' (resource_cost={ab_res.get('resource_cost')}, mv_cost={ab_res.get('mv_cost')}, failures={len(ab_res.get('failures') or [])}, contradiction={bool(ab_res.get('contradiction'))})."

                elif obj.kind == "hypothesis_test":
                    hyp = obj.metadata.get("hypothesis") or {}
                    if hyp.get("is_mechanic_hypothesis") or str(obj.target).startswith("mhyp_"):
                        exp_r = await self.run_controlled_hypothesis_experiment(
                            str(hyp.get("hypothesis_id") or obj.target),
                            max_trials=1,
                            include_control_arm=False,
                        )
                        h_after = exp_r.get("hypothesis") or {}
                        outcome = "succeeded" if exp_r.get("trials_recorded", 0) > 0 else "no_change"
                        lesson = (
                            f"Mechanic hypothesis {exp_r['hypothesis_id']}: "
                            f"status={h_after.get('status')}, clean_trials={h_after.get('clean_trial_count')}."
                        )
                    else:
                        hyp = hyp or self.brain.db.get_research_hypothesis(obj.target) or {}
                        cmds = list(hyp.get("test_commands") or [])
                        if cmds:
                            r_h = await self._send_and_archive(cmds[0], category="hypothesis", respect_cooldown=False)
                            sig_h = _collect(r_h, cmds[0])
                            after_h = self.brain.db.get_character_state()
                            res_delta = (
                                str(max(0, int(before_st["resource_cur"]) - int(after_h["resource_cur"])))
                                if (hyp.get("field_name") == "resource_cost" and before_st.get("resource_cur") is not None and after_h.get("resource_cur") is not None)
                                else (" | ".join(r_h.get("plain_lines") or [])[:120])
                            )
                            exp_v = str(hyp.get("expected_value") or "").strip().lower()
                            obs_norm = str(res_delta).strip().lower()
                            if not r_h.get("raw_lines"):
                                verdict = "inconclusive"
                            elif exp_v and (exp_v == obs_norm or exp_v in obs_norm):
                                verdict = "support"
                            elif sig_h.get("failures"):
                                verdict = "contradict"
                            elif exp_v:
                                verdict = "contradict"
                            else:
                                verdict = "support"
                            updated_h = self.record_hypothesis_observation(
                                str(hyp["hypothesis_id"]),
                                verdict=verdict,
                                observed_value=str(res_delta),
                                raw_lines=list(r_h.get("raw_lines") or []),
                            )
                            outcome = "succeeded" if verdict != "inconclusive" else "no_change"
                            lesson = f"Hypothesis {hyp['hypothesis_id']}: verdict={verdict}, tier={updated_h.get('evidence_tier')}."
                        else:
                            outcome = "no_change"

                elif obj.kind == "hunt_xp":
                    hunt_dest = obj.metadata.get("hunt_dest")
                    if hunt_dest and hasattr(self.brain, "mapper"):
                        if hunt_dest.get("action") == "move_to_mob_room" and hunt_dest.get("room_key"):
                            nav_r = await self.brain.mapper.navigate_to(str(hunt_dest["room_key"]), max_steps=20)
                            commands_used.append(f"navigate:{hunt_dest['room_key']}")
                            if nav_r.get("arrived"):
                                r_lk = await self._send_and_archive("look", category="exploration", respect_cooldown=False)
                                self._last_room_signals = dict(_collect(r_lk, "look"))
                                self._sync_room_from_lines(list(r_lk.get("plain_lines") or []), raw_lines=list(r_lk.get("raw_lines") or []))
                        elif hunt_dest.get("action") == "relocate_zone" and hunt_dest.get("area"):
                            tr_h = await self.brain.mapper.travel_to_destination(
                                destination_area=str(hunt_dest["area"]),
                                goal_room_key=hunt_dest.get("room_key"),
                                ladder=getattr(self.brain, "ladder", None),
                                world_intel=getattr(self.brain, "world_intel", None),
                            )
                            commands_used.append(f"relocate:{hunt_dest['area']}")
                            if tr_h.get("arrived"):
                                r_lk = await self._send_and_archive("look", category="exploration", respect_cooldown=False)
                                self._last_room_signals = dict(_collect(r_lk, "look"))
                                self._sync_room_from_lines(list(r_lk.get("plain_lines") or []), raw_lines=list(r_lk.get("raw_lines") or []), fallback_area=str(hunt_dest["area"]))

                    cur_hunt_st = self.brain.db.get_character_state()
                    target_kw = obj.target
                    target_mob_name = str((obj.metadata.get("mob") or {}).get("name") or (hunt_dest or {}).get("mob_name") or target_kw)
                    if obj.target != "active_combat" and hasattr(self.brain, "hunting"):
                        synth_room_lines = [
                            f"{m} is standing here."
                            for m in (self._last_room_signals.get("mobs") or [])
                            if str(m).strip()
                        ]
                        pick_res = await self.brain.hunting.pick_target(
                            cur_hunt_st,
                            room_lines=synth_room_lines or None,
                            confirm_consider=True,
                        )
                        commands_used.append("hunting:pick_target")
                        if not pick_res.get("found"):
                            outcome = "partial" if commands_used else "no_change"
                            lesson = f"No safe target in room ({pick_res.get('reason') or 'none_found'})."
                            pick_ok = False
                        else:
                            target_kw = str(pick_res["keyword"])
                            target_mob_name = str(pick_res["mob_name"])
                            pick_ok = True
                    else:
                        pick_ok = True

                    if pick_ok:
                        if target_kw == "active_combat":
                            target_kw = str(self.brain.db.get_kv("active_hunt_keyword") or "mob")
                            target_mob_name = str(self.brain.db.get_kv("active_hunt_target") or target_kw)
                        rot = self.brain.skills.build_combat_rotation(class_name=cur_hunt_st.get("class_name"))
                        if not cur_hunt_st.get("in_combat") and rot.pre_combat_buffs:
                            aff_low = " ".join(str(x).lower() for x in (assessment.get("affects") or []))
                            for buff_cmd in rot.pre_combat_buffs[:2]:
                                raw_cmd = str(buff_cmd or "").strip()
                                if not raw_cmd:
                                    continue
                                m_cast = re.match(r"^cast\s+['\"]([^'\"]+)['\"]", raw_cmd, flags=re.I)
                                sk_name = (m_cast.group(1) if m_cast else raw_cmd).strip("'\" ")
                                if not sk_name or sk_name.lower() in aff_low:
                                    continue
                                if not self.brain.db.character_has_usable_skill(
                                    str(cur_hunt_st.get("class_name") or ""), sk_name, int(cur_hunt_st.get("level") or 1), char_name=self.char_name
                                ):
                                    continue
                                r_bf = await self._send_and_archive(raw_cmd, category="combat", respect_cooldown=False)
                                _collect(r_bf, raw_cmd)

                        comb = self.brain.combat
                        comb.last_victory_info = None
                        rounds = 0
                        retreated = False
                        while (
                            rounds < 18
                            and not self.brain.kill_switch_active
                            and self.session.is_authenticated
                            and not died
                        ):
                            rounds += 1
                            c_step = await comb.run_combat_step(
                                target_kw,
                                rot.combat_actions,
                                mob_name=target_mob_name,
                            )
                            if c_step.get("action"):
                                commands_used.append(str(c_step["action"]))
                            c_lines = list(c_step.get("lines") or [])
                            if c_lines:
                                plain_collected.extend(strip_ansi(l) for l in c_lines)
                                sig_cs = extract_room_and_event_signals([strip_ansi(l) for l in c_lines])
                                xp_msg_gain += int(sig_cs.get("xp_gained") or 0)
                                kills += int(sig_cs.get("kills") or 0)
                                died = died or bool(sig_cs.get("died"))
                                if sig_cs.get("new_level_hint"):
                                    score_ov["level"] = max(int(score_ov.get("level") or 0), int(sig_cs["new_level_hint"]))
                                elif sig_cs.get("leveled_up"):
                                    score_ov["level"] = max(int(score_ov.get("level") or 0), int(assessment["level"]) + 1)

                            step_out = str(c_step.get("outcome") or "")
                            if comb.last_victory_info is not None:
                                v_xp = int(comb.last_victory_info.get("xp_gained") or 0)
                                if v_xp > xp_msg_gain:
                                    xp_msg_gain = v_xp
                                kills = max(kills, 1)
                                break
                            if step_out in ("target_not_here", "target_refused_avoided", "blocked_by_safety_gate", "guard_blocked"):
                                lesson = f"Combat stopped ({step_out}: {c_step.get('reason') or ''})."
                                break
                            if step_out in ("fled", "recall_escape", "recalled_instead_of_flee"):
                                retreated = True
                                lesson = f"Retreated safely from '{target_mob_name}' ({step_out})."
                                break
                            if step_out in ("waiting_combat_lag", "combat_lag", "concentration_lost"):
                                await asyncio.sleep(0.25)
                            elif step_out == "no_action_available":
                                st_na = self.brain.db.get_character_state()
                                if bool(st_na.get("in_combat")):
                                    await asyncio.sleep(0.35)
                                    r_poll = await self._send_and_archive("look", category="combat", respect_cooldown=False)
                                    sig_p = _collect(r_poll, "look")
                                    if sig_p.get("new_level_hint"):
                                        score_ov["level"] = max(int(score_ov.get("level") or 0), int(sig_p["new_level_hint"]))
                                    elif sig_p.get("leveled_up"):
                                        score_ov["level"] = max(int(score_ov.get("level") or 0), int(assessment["level"]) + 1)
                                    if comb.last_victory_info is not None:
                                        v_xp = int(comb.last_victory_info.get("xp_gained") or 0)
                                        if v_xp > xp_msg_gain:
                                            xp_msg_gain = v_xp
                                        kills = max(kills, 1)
                                        break
                                    if kills > 0 or died:
                                        break
                            st_loop = self.brain.db.get_character_state()
                            if (
                                not bool(st_loop.get("in_combat"))
                                and rounds >= 1
                                and kills == 0
                                and step_out not in ("ok", "waiting_combat_lag", "combat_lag", "concentration_lost")
                            ):
                                break

                        if kills > 0:
                            cur_after_c = self.brain.db.get_character_state()
                            equipped_any = False
                            if hasattr(self.brain, "equipment"):
                                try:
                                    await self.brain.equipment.loot_corpse_multipass(
                                        mob_name=target_mob_name, room_key=cur_after_c.get("room_key")
                                    )
                                    await self.brain.equipment.drain_identify_queue(max_items=5)
                                    lo_c = await self.brain.equipment.apply_best_known_loadout()
                                    if lo_c.get("equipped"):
                                        commands_used.append("equipment:auto_equip")
                                        equipped_any = True
                                    await self.brain.equipment.verify_and_sacrifice_corpse(
                                        mob_name=target_mob_name, room_key=cur_after_c.get("room_key")
                                    )
                                except Exception:
                                    pass
                            r_inv_k = await self._send_and_archive("inventory", category="equipment", respect_cooldown=False)
                            _collect(r_inv_k, "inventory")
                            inv_update = _parse_inventory_fallback(r_inv_k.get("plain_lines") or [])
                            if hasattr(self.brain.equipment, "parse_inventory_output") and r_inv_k.get("plain_lines"):
                                try:
                                    self.brain.equipment.parse_inventory_output(r_inv_k.get("plain_lines") or [])
                                except Exception:
                                    pass
                            if equipped_any:
                                r_eq_k = await self._send_and_archive("equipment", category="equipment", respect_cooldown=False)
                                _collect(r_eq_k, "equipment")
                                eq_update = _parse_equipment_fallback(r_eq_k.get("plain_lines") or [])
                            r_rl = await self._send_and_archive("look", category="exploration", respect_cooldown=False)
                            self._last_room_signals = dict(_collect(r_rl, "look"))
                            self._sync_room_from_lines(list(r_rl.get("plain_lines") or []), raw_lines=list(r_rl.get("raw_lines") or []))
                            outcome = "succeeded"
                            lesson = f"Defeated '{target_mob_name}' (+{xp_msg_gain} xp)."
                        elif died:
                            outcome = "failed"
                            lesson = f"Character died fighting '{target_mob_name}'; backing off strategy."
                        elif retreated:
                            outcome = "partial"
                        else:
                            outcome = "partial" if raw_collected or plain_collected else "no_change"

                else:
                    step_res = await self.brain.orchestrator.step_once()
                    commands_used.append(f"orchestrator:{obj.target}")
                    outcome = "succeeded" if step_res.get("executed") else "no_change"

        except FailedActionError as exc:
            outcome = "blocked"
            lesson = f"CommandGate blocked {obj.kind}:{obj.target} ({exc})."
        except ResearchTransportDisabledError:
            self._sync_character_profile(status="transitioned_to_mudlet")
            raise
        except Exception as exc:
            outcome = "failed"
            lesson = f"Cycle error in {obj.kind}: {type(exc).__name__}"
            logger.warning("Research progression cycle error (%s:%s): %s", obj.kind, obj.target, exc)

        duration = round(max(0.01, time.monotonic() - t0), 3)
        after_st = self.brain.db.get_character_state()
        lvl_before = int(before_prof.get("level") or before_st.get("level") or 1)
        lvl_after = max(lvl_before, int(score_ov.get("level") or after_st.get("level") or lvl_before))
        xp_before = int(before_prof.get("xp_cur") if before_prof.get("xp_cur") is not None else (before_st.get("xp_cur") or 0))
        xp_after = int(after_st.get("xp_cur") if after_st.get("xp_cur") is not None else xp_before)
        xp_delta = xp_msg_gain if xp_msg_gain > 0 else max(0, xp_after - xp_before)
        provenance = "live_observation" if raw_collected else "unverified"
        room_before = str(before_prof.get("current_room_key") or before_st.get("room_key") or "")
        room_after = str(after_st.get("room_key") or (f"vnum:{after_st['room_vnum']}" if after_st.get("room_vnum") is not None else room_before))
        state_diff = {
            "level_delta": lvl_after - lvl_before,
            "xp_delta": xp_delta,
            "kills": kills,
            "died": died,
            "quests_completed": quests_done,
            "room_changed": room_before != room_after,
            "commands_count": len(commands_used),
            "raw_line_count": len(raw_collected),
        }
        status_after = (
            "botstop"
            if self.brain.kill_switch_active
            else ("completed_target" if lvl_after >= self.target_level else "active")
        )
        updated_prof = self._sync_character_profile(
            extra_skills=skills_update,
            equipment=eq_update,
            inventory=inv_update,
            score_override={**score_ov, "level": lvl_after},
            current_objective=f"{obj.kind}:{obj.target}",
            status=status_after,
            add_xp=xp_delta,
            add_kills=kills,
            add_deaths=1 if died else 0,
            add_quests=quests_done,
            add_cycles=1,
            add_commands=len(commands_used),
            lesson=lesson or None,
        )
        step_id = self.brain.db.record_progression_step(
            self.char_name,
            session_id=self.session.session_id,
            cycle_num=cycle_num,
            objective_kind=obj.kind,
            objective_target=obj.target,
            score=obj.score,
            rationale=obj.rationale,
            strategy_key=obj.strategy_key,
            level_before=lvl_before,
            level_after=lvl_after,
            xp_before=xp_before,
            xp_after=xp_after,
            xp_delta=xp_delta,
            room_before=room_before,
            room_after=room_after,
            area_name=str(after_st.get("room_area") or obj.area_name or ""),
            commands=commands_used,
            outcome=outcome,
            duration_sec=duration,
            state_diff=state_diff,
            raw_excerpt="\n".join(plain_collected[:12]),
            provenance=provenance,
        )
        strat_stat = self._update_strategy_outcome(
            level_band=level_band_for(lvl_before),
            class_race_key=assessment["class_race_key"],
            strategy_key=obj.strategy_key,
            objective_kind=obj.kind,
            outcome=outcome,
            xp_delta=xp_delta,
            duration_sec=duration,
            died=died,
            lesson=lesson,
        )
        if lvl_after > lvl_before:
            self._recent_outcomes.clear()
        else:
            self._recent_outcomes.append((obj.kind, obj.target, outcome))
            if len(self._recent_outcomes) > 24:
                self._recent_outcomes = self._recent_outcomes[-24:]
        if hasattr(self.brain, "learning"):
            try:
                self.brain.learning.feed_into_systems(
                    skills=self.brain.skills,
                    combat=self.brain.combat,
                    current_area=updated_prof.get("current_area") or None,
                )
            except Exception:
                pass
        return {
            "step_id": step_id,
            "cycle_num": cycle_num,
            "char_name": self.char_name,
            "objective": obj.to_dict(),
            "commands": commands_used,
            "outcome": outcome,
            "provenance": provenance,
            "duration_sec": duration,
            "state_diff": state_diff,
            "lesson": lesson,
            "strategy_stat": strat_stat,
            "level": updated_prof["level"],
            "total_xp_gained": updated_prof["total_xp_gained"],
        }

    async def run_progression_loop(
        self,
        *,
        max_cycles: int = 25,
        max_duration_sec: float = 300.0,
        target_level: Optional[int] = None,
        stop_on_consecutive_failures: int = 8,
    ) -> dict[str, Any]:
        """Run the autonomous Phase 1 research & progression loop across multiple cycles."""
        if target_level is not None:
            self.target_level = max(2, min(100, int(target_level)))
        self.session._assert_research_allowed()
        if self.brain.kill_switch_active:
            self._sync_character_profile(status="botstop")
            return {
                "char_name": self.char_name,
                "session_id": self.session.session_id,
                "cycles_run": 0,
                "stop_reason": "botstop_engaged",
                "elapsed_sec": 0.0,
                "cycles": [],
                "report": self.build_progress_report(),
            }
        self._assert_active_phase1()
        if not self._initialized:
            await self.initialize_character()

        t_start = time.monotonic()
        cycles: list[dict[str, Any]] = []
        consecutive_failures = 0
        stop_reason = "max_cycles_reached"

        for _ in range(max(1, int(max_cycles))):
            if self.brain.kill_switch_active:
                stop_reason = "botstop_engaged"
                self._sync_character_profile(status="botstop")
                break
            if self.brain.is_mudlet_gameplay_locked() or self.brain.runtime_phase != "dev_research":
                stop_reason = "transitioned_to_mudlet_gameplay"
                self._sync_character_profile(status="transitioned_to_mudlet")
                break
            if not self.session.is_authenticated:
                reconnected = await self.session.wait_for_reconnect(timeout_sec=10.0)
                if not reconnected:
                    stop_reason = "disconnected"
                    self._sync_character_profile(status="paused")
                    break
            if (time.monotonic() - t_start) >= float(max_duration_sec):
                stop_reason = "max_duration_reached"
                self._sync_character_profile(status="paused")
                break
            cur_prof = self.brain.db.get_research_character(self.char_key) or {}
            if int(cur_prof.get("level") or 1) >= self.target_level:
                stop_reason = "target_level_reached"
                self._sync_character_profile(status="completed_target")
                break

            try:
                step = await self.execute_cycle()
            except ResearchTransportDisabledError:
                stop_reason = "transitioned_to_mudlet_gameplay"
                break
            except FailedActionError:
                stop_reason = "botstop_engaged" if self.brain.kill_switch_active else "command_gate_blocked"
                break

            cycles.append(step)
            if step["outcome"] in ("failed", "blocked"):
                consecutive_failures += 1
                if consecutive_failures >= max(1, int(stop_on_consecutive_failures)):
                    stop_reason = "consecutive_failures_limit"
                    self._sync_character_profile(status="paused")
                    break
            else:
                consecutive_failures = 0

            if int(step.get("level") or 1) >= self.target_level:
                stop_reason = "target_level_reached"
                break
            await asyncio.sleep(0)

        return {
            "char_name": self.char_name,
            "session_id": self.session.session_id,
            "cycles_run": len(cycles),
            "stop_reason": stop_reason,
            "elapsed_sec": round(time.monotonic() - t_start, 3),
            "cycles": cycles,
            "report": self.build_progress_report(),
        }

    def build_progress_report(self, *, include_recent_steps: int = 10) -> dict[str, Any]:
        rep = build_saved_progress_report(self.brain.db, self.char_name, include_recent_steps=include_recent_steps)
        rep["blockers"] = list(self._blockers)
        rep["transport_phase"] = self.brain.runtime_phase
        return rep

    def compare_characters(self) -> dict[str, Any]:
        return compare_saved_characters(self.brain.db)
